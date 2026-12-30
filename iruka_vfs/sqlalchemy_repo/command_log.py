from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import insert
from sqlalchemy.orm import Session


@dataclass(frozen=True)
class SQLAlchemyCommandLogRepository:
    VirtualShellCommand: type[Any]

    def stage_command_log(self, db: Session, payload: dict[str, Any]) -> int:
        """Allocate the log id inside the caller's transaction without committing it."""
        row = self.VirtualShellCommand(**payload)
        db.add(row)
        db.flush([row])
        return int(row.id)

    def create_command_log(self, db: Session, payload: dict[str, Any]) -> int:
        command_id = self.stage_command_log(db, payload)
        db.commit()
        return command_id

    def bulk_insert_command_logs(self, db: Session, payloads: list[dict[str, Any]]) -> None:
        if not payloads:
            return
        db.execute(insert(self.VirtualShellCommand), payloads)
        db.commit()

