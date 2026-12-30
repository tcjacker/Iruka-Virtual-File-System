from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import false, select, text, update
from sqlalchemy.orm import Session

_CHECKPOINT_KEY = "_iruka_checkpoint_v1"


def checkpoint_payload(session) -> dict:
    return (session.env_json or {}).get(_CHECKPOINT_KEY) or {}


@dataclass(frozen=True)
class SQLAlchemySessionRepository:
    VirtualShellSession: type[Any]

    def _active_session(self, workspace_id: int, tenant_key: str):
        return (
            select(self.VirtualShellSession)
            .where(
                self.VirtualShellSession.tenant_id == tenant_key,
                self.VirtualShellSession.workspace_id == workspace_id,
                self.VirtualShellSession.status == "active",
            )
            .order_by(self.VirtualShellSession.id.desc())
            .limit(1)
        )

    def get_active_session(self, db: Session, workspace_id: int, tenant_key: str) -> Any | None:
        return db.scalar(self._active_session(workspace_id, tenant_key))

    @staticmethod
    def checkpoint_id(session) -> str | None:
        receipt = (session.env_json or {}).get(_CHECKPOINT_KEY)
        return receipt["id"] if receipt is not None else None

    def lock_checkpoint_session(self, db: Session, workspace_id: int, tenant_key: str):
        """Serialize checkpoints even when the previous worker loses its Redis lease."""
        if db.get_bind().dialect.name == "sqlite":
            # SQLite has no FOR UPDATE. Reserve the writer before reading the
            # receipt, so an older worker cannot commit after this decision.
            if not db.connection().connection.driver_connection.in_transaction:
                db.execute(text("BEGIN IMMEDIATE"))
            else:
                # sqlite3 autocommit=False and engine begin hooks may have
                # opened a deferred transaction. A zero-row UPDATE takes the
                # writer lock without changing any sessions or nesting BEGIN.
                model = self.VirtualShellSession
                db.execute(update(model).where(false()).values(id=model.id))
        # PG: NO KEY UPDATE still permits the shell command log's FK checks.
        session = db.scalar(self._active_session(workspace_id, tenant_key).with_for_update(key_share=True))
        receipt = (session.env_json or {}).get(_CHECKPOINT_KEY) if session is not None else None
        return session, receipt

    def save_checkpoint_receipt(self, db: Session, session, receipt: dict[str, Any]) -> None:
        # One receipt per session, committed in the same transaction as its files.
        session.env_json = {**(session.env_json or {}), _CHECKPOINT_KEY: receipt}
        db.add(session)

    def create_session(
        self,
        db: Session,
        *,
        tenant_key: str,
        workspace_id: int,
        cwd_node_id: int,
        env_json: dict[str, Any],
        status: str,
    ) -> Any:
        session = self.VirtualShellSession(
            tenant_id=tenant_key,
            workspace_id=workspace_id,
            cwd_node_id=cwd_node_id,
            env_json=env_json,
            status=status,
        )
        db.add(session)
        db.flush()
        return session

    def update_session_cwd(
        self,
        db: Session,
        *,
        session_id: int,
        tenant_key: str,
        cwd_node_id: int,
    ) -> bool:
        session = db.get(self.VirtualShellSession, session_id)
        if not session or str(getattr(session, "tenant_id", "") or "") != tenant_key:
            return False
        session.cwd_node_id = cwd_node_id
        db.add(session)
        return True

