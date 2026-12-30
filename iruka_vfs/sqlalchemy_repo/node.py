from __future__ import annotations

from dataclasses import dataclass
from graphlib import TopologicalSorter
from typing import Any
from uuid import uuid4

from sqlalchemy import String, cast, delete, select, text, update
from sqlalchemy.orm import Session

from iruka_vfs.errors import WorkspaceRowsMissing


@dataclass(frozen=True)
class SQLAlchemyNodeRepository:
    VirtualFileNode: type[Any]

    def get_root(self, db: Session, workspace_id: int, tenant_key: str) -> Any | None:
        return db.scalars(
            select(self.VirtualFileNode)
            .where(
                self.VirtualFileNode.tenant_id == tenant_key,
                self.VirtualFileNode.workspace_id == workspace_id,
                self.VirtualFileNode.parent_id.is_(None),
                self.VirtualFileNode.name == "",
            )
        ).first()

    def get_child(
        self,
        db: Session,
        *,
        tenant_key: str,
        workspace_id: int,
        parent_id: int,
        name: str,
        node_type: str,
    ) -> Any | None:
        return db.scalars(
            select(self.VirtualFileNode).where(
                self.VirtualFileNode.tenant_id == tenant_key,
                self.VirtualFileNode.workspace_id == workspace_id,
                self.VirtualFileNode.parent_id == parent_id,
                self.VirtualFileNode.name == name,
                self.VirtualFileNode.node_type == node_type,
            )
        ).first()

    def create_node(
        self,
        db: Session,
        *,
        tenant_key: str,
        workspace_id: int,
        parent_id: int | None,
        name: str,
        node_type: str,
        content_text: str,
        version_no: int,
    ) -> Any:
        node = self.VirtualFileNode(
            tenant_id=tenant_key,
            workspace_id=workspace_id,
            parent_id=parent_id,
            name=name,
            node_type=node_type,
            content_text=content_text,
            version_no=version_no,
        )
        db.add(node)
        db.flush()
        return node

    def bulk_create_nodes(
        self,
        db: Session,
        *,
        tenant_key: str,
        workspace_id: int,
        payloads: list[dict[str, Any]],
    ) -> list[Any]:
        rows = [
            self.VirtualFileNode(
                tenant_id=tenant_key,
                workspace_id=workspace_id,
                parent_id=payload.get("parent_id"),
                name=str(payload.get("name") or ""),
                node_type=str(payload.get("node_type") or "file"),
                content_text=str(payload.get("content_text") or ""),
                version_no=int(payload.get("version_no") or 1),
            )
            for payload in payloads
        ]
        if rows:
            db.add_all(rows)
            db.flush()
        return rows

    def get_node(self, db: Session, node_id: int, tenant_key: str) -> Any | None:
        return db.scalars(
            select(self.VirtualFileNode).where(
                self.VirtualFileNode.tenant_id == tenant_key,
                self.VirtualFileNode.id == node_id,
            )
        ).first()

    def list_workspace_nodes(self, db: Session, workspace_id: int, tenant_key: str) -> list[Any]:
        return list(
            db.scalars(
                select(self.VirtualFileNode)
                .where(
                    self.VirtualFileNode.tenant_id == tenant_key,
                    self.VirtualFileNode.workspace_id == workspace_id,
                )
                .order_by(
                    self.VirtualFileNode.parent_id.asc(),
                    self.VirtualFileNode.node_type.asc(),
                    self.VirtualFileNode.name.asc(),
                )
            ).all()
        )

    def require_workspace_nodes(
        self, db: Session, *, tenant_key: str, workspace_id: int, node_ids: set[int]
    ) -> None:
        """Check both ends of each pending parent link before updating by id.

        A deleted SQLite row's id may already belong to another workspace
        of this tenant. Foreign keys alone would allow that cross-tree link.
        """
        model = self.VirtualFileNode
        ids = sorted(node_ids)
        for offset in range(0, len(ids), 500):
            batch = ids[offset : offset + 500]
            present = db.scalars(
                select(model.id)
                .where(model.tenant_id == tenant_key, model.workspace_id == workspace_id, model.id.in_(batch))
                .order_by(model.id)
                .with_for_update()
            )
            missing = set(batch).difference(present)
            if missing:
                raise WorkspaceRowsMissing(f"workspace {workspace_id} is missing node {min(missing)}")

    def stage_reused_paths(
        self,
        db: Session,
        *,
        tenant_key: str,
        workspace_id: int,
        vacating_ids: set[int],
        destinations: dict[tuple[int, str], int],
    ) -> bool:
        """Free names reused by another node in the same checkpoint transaction.

        The unique constraint on sibling names is immediate. A swap has no valid
        ordering of the two final UPDATEs. Only move rows that this checkpoint
        will itself rename or delete, never an unrelated occupant of a path.
        """
        model = self.VirtualFileNode
        owned = (model.tenant_id == tenant_key, model.workspace_id == workspace_id)
        ids = sorted(vacating_ids)
        staged = False
        for offset in range(0, len(ids), 500):
            rows = db.execute(
                select(model.id, model.parent_id, model.name).where(*owned, model.id.in_(ids[offset : offset + 500]))
            )
            blockers = [
                node_id for node_id, parent_id, name in rows
                if destinations.get((parent_id, name), node_id) != node_id
            ]
            if blockers:
                db.execute(
                    update(model).where(*owned, model.id.in_(blockers)).values(
                        name=f".iruka-{uuid4().hex}-" + cast(model.id, String)
                    ),
                    execution_options={"synchronize_session": False},
                )
                staged = True
        return staged

    def update_node_content(
        self,
        db: Session,
        *,
        node_id: int,
        tenant_key: str,
        parent_id: int | None,
        name: str,
        node_type: str,
        content_text: str,
        version_no: int,
    ) -> bool:
        node = self.get_node(db, node_id, tenant_key)
        if not node:
            return False
        node.parent_id = parent_id
        node.name = name
        node.node_type = node_type
        node.content_text = content_text
        node.version_no = version_no
        db.add(node)
        return True

    def delete_nodes(self, db: Session, *, tenant_key: str, workspace_id: int, node_ids: list[int]) -> None:
        if len(node_ids) > 500:
            # An unsaved move can make the mirror's removal order differ from
            # the foreign keys that still exist between DELETE statements.
            model = self.VirtualFileNode
            parents = {}
            for offset in range(0, len(node_ids), 500):
                rows = db.execute(
                    select(model.id, model.parent_id).where(
                        model.tenant_id == tenant_key,
                        model.workspace_id == workspace_id,
                        model.id.in_(node_ids[offset : offset + 500]),
                    )
                )
                parents.update((node_id, parent_id) for node_id, parent_id in rows)
            order = TopologicalSorter()
            for node_id, parent_id in parents.items():
                order.add(node_id)
                if parent_id in parents:
                    order.add(parent_id, node_id)
            node_ids = list(order.static_order())
        # In order, so a directory goes in the same statement as its contents or a later one.
        for offset in range(0, len(node_ids), 500):
            db.execute(
                delete(self.VirtualFileNode).where(
                    self.VirtualFileNode.tenant_id == tenant_key,
                    self.VirtualFileNode.workspace_id == workspace_id,
                    self.VirtualFileNode.id.in_([int(node_id) for node_id in node_ids[offset : offset + 500]]),
                ),
                execution_options={"synchronize_session": False},
            )

    def touch_node(self, db: Session, *, node: Any) -> None:
        db.add(node)
        db.flush()

    def search_subtree_files(
        self,
        db: Session,
        *,
        tenant_key: str,
        workspace_id: int,
        root_id: int,
        pattern: str,
        use_case_insensitive: bool,
        use_literal_case_sensitive: bool,
    ) -> list[dict[str, Any]]:
        sql_filter = ""
        params: dict[str, Any] = {
            "tenant_id": tenant_key,
            "workspace_id": workspace_id,
            "root_id": root_id,
        }
        if use_case_insensitive:
            sql_filter = "AND content_text ILIKE '%' || :needle_ci || '%'"
            params["needle_ci"] = pattern
        elif use_literal_case_sensitive:
            sql_filter = "AND content_text LIKE '%' || :needle_cs || '%'"
            params["needle_cs"] = pattern

        rows = db.execute(
            text(
                f"""
                WITH RECURSIVE subtree AS (
                  SELECT id, parent_id, node_type, name, content_text, ''::text AS rel_path
                  FROM virtual_file_nodes
                  WHERE tenant_id = :tenant_id AND workspace_id = :workspace_id AND id = :root_id
                  UNION ALL
                  SELECT c.id, c.parent_id, c.node_type, c.name, c.content_text,
                         CASE WHEN s.rel_path = '' THEN c.name ELSE s.rel_path || '/' || c.name END AS rel_path
                  FROM virtual_file_nodes c
                  JOIN subtree s ON c.parent_id = s.id
                  WHERE c.tenant_id = :tenant_id AND c.workspace_id = :workspace_id
                )
                SELECT id, rel_path, content_text
                FROM subtree
                WHERE node_type = 'file'
                {sql_filter}
                ORDER BY rel_path
                """
            ),
            params,
        ).mappings()
        return [dict(row) for row in rows]

