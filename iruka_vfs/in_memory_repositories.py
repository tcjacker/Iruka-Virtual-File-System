from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from threading import Lock
from typing import Any

from iruka_vfs.repositories import VFSRepositories
from iruka_vfs.timeutil import utc_now


def _construct_row(row_type: type[Any], **payload: Any) -> Any:
    annotations = getattr(row_type, "__annotations__", {})
    if annotations:
        filtered = {key: value for key, value in payload.items() if key in annotations}
        return row_type(**filtered)
    try:
        return row_type(**payload)
    except TypeError:
        filtered = {}
        for key, value in payload.items():
            if hasattr(row_type, key):
                filtered[key] = value
        return row_type(**filtered)


_PURGED_SESSION_MEMORY = 4096


@dataclass
class _InMemoryRepoState:
    next_session_id: int = 1
    next_node_id: int = 1
    next_command_log_id: int = 1
    workspaces: dict[tuple[str, int], Any] | None = None
    sessions: dict[int, Any] | None = None
    nodes: dict[int, Any] | None = None
    command_logs: dict[int, dict[str, Any]] | None = None
    # Recently purged session ids, newest last. Bounded: it only has to outlive the
    # async log queue, which drains within moments.
    purged_session_ids: dict[int, None] | None = None
    lock: Lock | None = None
    # Root lookup and walking existing parents are on every seed-file write.
    # Keep them independent of the number of nodes across all workspaces.
    nodes_by_path: dict[tuple[str, int, int | None, str], int] = field(default_factory=dict, init=False)

    def __post_init__(self) -> None:
        if self.workspaces is None:
            self.workspaces = {}
        if self.sessions is None:
            self.sessions = {}
        if self.nodes is None:
            self.nodes = {}
        for node in self.nodes.values():
            self.index_node(node)
        if self.command_logs is None:
            self.command_logs = {}
        if self.purged_session_ids is None:
            self.purged_session_ids = {}
        if self.lock is None:
            self.lock = Lock()

    # The dicts are shared by every workspace of the process, so no workspace lock covers
    # them: another thread may add a row while this one looks through them. Rows are added
    # and removed under ``lock``, and loops go over a copy taken under it.
    def all_sessions(self) -> list[Any]:
        with self.lock:
            return list(self.sessions.values())

    def all_nodes(self) -> list[Any]:
        with self.lock:
            return list(self.nodes.values())

    def index_node(self, node) -> None:
        self.nodes_by_path[(node.tenant_id, node.workspace_id, node.parent_id, node.name)] = int(node.id)

    def unindex_node(self, node) -> None:
        key = (node.tenant_id, node.workspace_id, node.parent_id, node.name)
        # In a name swap or delete-and-recreate, the replacement may already
        # own this key by the time the previous owner is moved or removed.
        if self.nodes_by_path.get(key) == node.id:
            del self.nodes_by_path[key]


@dataclass(frozen=True)
class InMemoryWorkspaceRepository:
    AgentWorkspace: type[Any]
    state: _InMemoryRepoState
    # There is no workspace row a host has to commit first: update_workspace_metadata adds it.
    creates_missing_workspace = True

    def get_workspace(self, db, workspace_id: int, tenant_key: str) -> Any | None:
        return self.state.workspaces.get((tenant_key, int(workspace_id)))

    def purge_workspace(self, db, *, workspace_id: int, tenant_key: str) -> dict[str, int]:
        """Drop everything these repositories hold for one workspace.

        Only the in-memory repositories offer this: their data cannot outlive the process
        and nothing else would ever free it.
        """
        state = self.state
        target = int(workspace_id)

        def owned(row: Any) -> bool:
            return int(getattr(row, "workspace_id", -1)) == target and str(getattr(row, "tenant_id", "")) == str(tenant_key)

        with state.lock:
            node_ids = [node_id for node_id, node in state.nodes.items() if owned(node)]
            session_ids = {session_id for session_id, session in state.sessions.items() if owned(session)}
            log_ids = [
                log_id
                for log_id, payload in state.command_logs.items()
                if payload.get("session_id") is not None and int(payload["session_id"]) in session_ids
            ]
            for node_id in node_ids:
                state.unindex_node(state.nodes.pop(node_id))
            for session_id in session_ids:
                state.sessions.pop(session_id, None)
            for log_id in log_ids:
                state.command_logs.pop(log_id, None)
            state.workspaces.pop((tenant_key, target), None)
            # Logs still queued for the async writer must not land after the purge.
            for session_id in session_ids:
                state.purged_session_ids[int(session_id)] = None
            while len(state.purged_session_ids) > _PURGED_SESSION_MEMORY:
                state.purged_session_ids.pop(next(iter(state.purged_session_ids)))
        return {"nodes": len(node_ids), "sessions": len(session_ids), "command_logs": len(log_ids)}

    def update_workspace_metadata(
        self,
        db,
        *,
        workspace_id: int,
        tenant_key: str,
        metadata_json: dict[str, Any],
    ) -> bool:
        workspace = self.get_workspace(db, workspace_id, tenant_key)
        if workspace is None:
            workspace = _construct_row(
                self.AgentWorkspace,
                id=int(workspace_id),
                tenant_id=tenant_key,
                metadata_json=dict(metadata_json),
            )
            self.state.workspaces[(tenant_key, int(workspace_id))] = workspace
        workspace.metadata_json = dict(metadata_json)
        if hasattr(workspace, "tenant_id"):
            workspace.tenant_id = tenant_key
        return True


@dataclass(frozen=True)
class InMemorySessionRepository:
    VirtualShellSession: type[Any]
    state: _InMemoryRepoState

    def get_active_session(self, db, workspace_id: int, tenant_key: str) -> Any | None:
        sessions = [
            session
            for session in self.state.all_sessions()
            if int(getattr(session, "workspace_id", 0)) == int(workspace_id)
            and str(getattr(session, "tenant_id", "") or "") == tenant_key
            and str(getattr(session, "status", "")) == "active"
        ]
        sessions.sort(key=lambda item: int(getattr(item, "id", 0)), reverse=True)
        return sessions[0] if sessions else None

    def create_session(
        self,
        db,
        *,
        tenant_key: str,
        workspace_id: int,
        cwd_node_id: int,
        env_json: dict[str, Any],
        status: str,
    ) -> Any:
        with self.state.lock:
            session_id = self.state.next_session_id
            self.state.next_session_id += 1
        session = _construct_row(
            self.VirtualShellSession,
            id=session_id,
            tenant_id=tenant_key,
            workspace_id=int(workspace_id),
            cwd_node_id=int(cwd_node_id),
            env_json=dict(env_json),
            status=status,
        )
        if hasattr(session, "created_at"):
            session.created_at = utc_now()
        if hasattr(session, "updated_at"):
            session.updated_at = utc_now()
        with self.state.lock:
            self.state.sessions[int(session_id)] = session
        return session

    def update_session_cwd(
        self,
        db,
        *,
        session_id: int,
        tenant_key: str,
        cwd_node_id: int,
    ) -> bool:
        session = self.state.sessions.get(int(session_id))
        if not session or str(getattr(session, "tenant_id", "") or "") != tenant_key:
            return False
        session.cwd_node_id = int(cwd_node_id)
        if hasattr(session, "updated_at"):
            session.updated_at = utc_now()
        return True


@dataclass(frozen=True)
class InMemoryNodeRepository:
    VirtualFileNode: type[Any]
    state: _InMemoryRepoState

    def get_root(self, db, workspace_id: int, tenant_key: str) -> Any | None:
        with self.state.lock:
            node_id = self.state.nodes_by_path.get((tenant_key, int(workspace_id), None, ""))
            return self.state.nodes.get(node_id) if node_id is not None else None

    def get_child(
        self,
        db,
        *,
        tenant_key: str,
        workspace_id: int,
        parent_id: int,
        name: str,
        node_type: str,
    ) -> Any | None:
        with self.state.lock:
            node_id = self.state.nodes_by_path.get((tenant_key, int(workspace_id), int(parent_id), name))
            node = self.state.nodes.get(node_id) if node_id is not None else None
            return node if node is not None and node.node_type == node_type else None

    def create_node(
        self,
        db,
        *,
        tenant_key: str,
        workspace_id: int,
        parent_id: int | None,
        name: str,
        node_type: str,
        content_text: str,
        version_no: int,
    ) -> Any:
        with self.state.lock:
            node_id = self.state.next_node_id
            self.state.next_node_id += 1
        now = utc_now()
        node = _construct_row(
            self.VirtualFileNode,
            id=node_id,
            tenant_id=tenant_key,
            workspace_id=int(workspace_id),
            parent_id=parent_id,
            name=name,
            node_type=node_type,
            content_text=content_text,
            version_no=int(version_no),
            created_at=now,
            updated_at=now,
        )
        with self.state.lock:
            self.state.nodes[int(node_id)] = node
            self.state.index_node(node)
        return node

    def bulk_create_nodes(
        self,
        db,
        *,
        tenant_key: str,
        workspace_id: int,
        payloads: list[dict[str, Any]],
    ) -> list[Any]:
        return [
            self.create_node(
                db,
                tenant_key=tenant_key,
                workspace_id=workspace_id,
                parent_id=payload.get("parent_id"),
                name=str(payload.get("name") or ""),
                node_type=str(payload.get("node_type") or "file"),
                content_text=str(payload.get("content_text") or ""),
                version_no=int(payload.get("version_no") or 1),
            )
            for payload in payloads
        ]

    def get_node(self, db, node_id: int, tenant_key: str) -> Any | None:
        node = self.state.nodes.get(int(node_id))
        if not node or str(getattr(node, "tenant_id", "") or "") != tenant_key:
            return None
        return node

    def list_workspace_nodes(self, db, workspace_id: int, tenant_key: str) -> list[Any]:
        nodes = [
            node
            for node in self.state.all_nodes()
            if str(getattr(node, "tenant_id", "") or "") == tenant_key
            and int(getattr(node, "workspace_id", 0)) == int(workspace_id)
        ]
        nodes.sort(
            key=lambda item: (
                -1 if getattr(item, "parent_id", None) is None else int(item.parent_id),
                str(getattr(item, "node_type", "") or ""),
                str(getattr(item, "name", "") or ""),
            )
        )
        return nodes

    def update_node_content(
        self,
        db,
        *,
        node_id: int,
        tenant_key: str,
        parent_id: int | None,
        name: str,
        node_type: str,
        content_text: str,
        version_no: int,
    ) -> bool:
        with self.state.lock:
            node = self.get_node(db, node_id, tenant_key)
            if not node:
                return False
            self.state.unindex_node(node)
            node.parent_id = parent_id
            node.name = name
            node.node_type = node_type
            node.content_text = content_text
            node.version_no = int(version_no)
            if hasattr(node, "updated_at"):
                node.updated_at = utc_now()
            self.state.index_node(node)
        return True

    def delete_nodes(self, db, *, tenant_key: str, workspace_id: int, node_ids: list[int]) -> None:
        with self.state.lock:
            for node_id in node_ids:
                node = self.state.nodes.get(int(node_id))
                if node is not None and node.tenant_id == tenant_key and int(node.workspace_id) == int(workspace_id):
                    self.state.unindex_node(node)
                    self.state.nodes.pop(int(node_id), None)

    def touch_node(self, db, *, node: Any) -> None:
        if hasattr(node, "updated_at"):
            node.updated_at = utc_now()

    def search_subtree_files(
        self,
        db,
        *,
        tenant_key: str,
        workspace_id: int,
        root_id: int,
        pattern: str,
        use_case_insensitive: bool,
        use_literal_case_sensitive: bool,
    ) -> list[dict[str, Any]]:
        nodes = {int(node.id): node for node in self.list_workspace_nodes(db, workspace_id, tenant_key)}
        results: list[dict[str, Any]] = []

        def matches(content_text: str) -> bool:
            if use_case_insensitive:
                return pattern.lower() in content_text.lower()
            if use_literal_case_sensitive:
                return pattern in content_text
            return True

        children = {}
        for node in nodes.values():
            children.setdefault(node.parent_id, []).append(node)
        # Build the adjacency list once, then visit only the requested subtree.
        pending = [(int(root_id), "")]
        seen: set[int] = set()
        while pending:
            node_id, rel_path = pending.pop()
            if node_id in seen:
                from iruka_vfs.mirror.indexing import WorkspaceTreeCorruptError

                raise WorkspaceTreeCorruptError(workspace_id, node_id)
            seen.add(node_id)
            current = nodes.get(node_id)
            if current is None:
                continue
            if str(getattr(current, "node_type", "") or "") == "file":
                content_text = str(getattr(current, "content_text", "") or "")
                if matches(content_text):
                    results.append({"id": int(current.id), "rel_path": rel_path, "content_text": content_text})
            for child in children.get(node_id, ()):
                name = str(getattr(child, "name", "") or "")
                child_path = name if not rel_path else f"{rel_path}/{name}"
                pending.append((int(child.id), child_path))
        results.sort(key=lambda item: str(item["rel_path"]))
        return results


@dataclass(frozen=True)
class InMemoryCommandLogRepository:
    state: _InMemoryRepoState

    def create_command_log(self, db, payload: dict[str, Any]) -> int:
        from iruka_vfs.constants import VFS_IN_MEMORY_COMMAND_LOG_MAX

        session_id = payload.get("session_id")
        with self.state.lock:
            command_log_id = self.state.next_command_log_id
            self.state.next_command_log_id += 1
            if session_id is not None and int(session_id) in self.state.purged_session_ids:
                return int(command_log_id)
            self.state.command_logs[int(command_log_id)] = {"id": int(command_log_id), **dict(payload)}
            # Keep the newest entries only: this store has no other way to shrink.
            while VFS_IN_MEMORY_COMMAND_LOG_MAX > 0 and len(self.state.command_logs) > VFS_IN_MEMORY_COMMAND_LOG_MAX:
                self.state.command_logs.pop(next(iter(self.state.command_logs)))
        return int(command_log_id)

    def bulk_insert_command_logs(self, db, payloads: list[dict[str, Any]]) -> None:
        for payload in payloads:
            self.create_command_log(db, payload)


def build_in_memory_repositories(dependencies) -> VFSRepositories:
    state = _InMemoryRepoState()
    return VFSRepositories(
        workspace=InMemoryWorkspaceRepository(AgentWorkspace=dependencies.AgentWorkspace, state=state),
        session=InMemorySessionRepository(VirtualShellSession=dependencies.VirtualShellSession, state=state),
        node=InMemoryNodeRepository(VirtualFileNode=dependencies.VirtualFileNode, state=state),
        command_log=InMemoryCommandLogRepository(state=state),
    )
