from __future__ import annotations

import hashlib
import re
from typing import Any

from sqlalchemy.orm import Session

from iruka_vfs.dependencies import get_vfs_dependencies
from iruka_vfs.models import WorkspaceMirror
from iruka_vfs import runtime_state


def _settings():
    return get_vfs_dependencies().settings


def workspace_tenant_key(workspace: Any) -> str:
    metadata = dict(workspace.metadata_json or {})
    settings = _settings()
    tenant_key = str(
        getattr(workspace, "tenant_id", "")
        or metadata.get("tenant_id")
        or metadata.get("tenant")
        or settings.default_tenant_id
    ).strip()
    return tenant_key or settings.default_tenant_id


def normalize_tenant_id(tenant_id: str | None) -> str:
    settings = _settings()
    normalized = str(tenant_id or "").strip()
    return normalized or settings.default_tenant_id


def assert_workspace_tenant(workspace: Any, tenant_id: str | None) -> str:
    expected = workspace_tenant_key(workspace)
    requested = normalize_tenant_id(tenant_id)
    if expected != requested:
        raise PermissionError(f"tenant mismatch: workspace tenant is '{expected}', requested '{requested}'")
    return expected


def set_active_workspace_mirror(mirror: WorkspaceMirror | None) -> None:
    runtime_state.active_workspace_context.mirror = mirror


def set_active_workspace_tenant(tenant_key: str | None) -> None:
    runtime_state.active_workspace_context.tenant_key = tenant_key


def set_active_workspace_scope(scope_key: str | None) -> None:
    runtime_state.active_workspace_context.scope_key = scope_key


MAX_AGENTS_PER_WORKSPACE = 256
_AGENT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@-]{0,63}")


def normalize_agent_name(agent: str | None) -> str | None:
    """None for the unnamed caller; otherwise the name, checked."""
    if agent is None:
        return None
    name = str(agent)
    if not _AGENT_NAME.fullmatch(name):
        raise ValueError(
            f"invalid agent name {agent!r}: use 1-64 characters from letters, digits and _ . : @ -, starting with a letter or digit"
        )
    return name


def set_active_agent(agent: str | None) -> None:
    runtime_state.active_workspace_context.agent = agent


def active_agent() -> str | None:
    return getattr(runtime_state.active_workspace_context, "agent", None)


def mirror_cwd_node_id(mirror: WorkspaceMirror, agent: str | None) -> int:
    """The working directory of ``agent``, or of the unnamed caller.

    An agent starts in /workspace, and goes back there when its directory was removed
    by somebody else.
    """
    if agent is None:
        return int(mirror.cwd_node_id)
    node_id = (mirror.agents.get(agent) or {}).get("cwd")
    node = mirror.nodes.get(int(node_id)) if node_id is not None else None
    if node is not None and node.node_type == "dir":
        return int(node_id)
    from iruka_vfs import constants

    home = mirror.path_to_id.get(constants.VFS_ROOT)
    return int(home if home is not None else mirror.root_id)


def agent_state(mirror: WorkspaceMirror, agent: str) -> dict[str, Any]:
    """Return mutable state for an agent whose cwd or guidance is changing."""
    state = mirror.agents.get(agent)
    if state is None:
        if len(mirror.agents) >= MAX_AGENTS_PER_WORKSPACE:
            raise ValueError(f"too many agents in one workspace (limit {MAX_AGENTS_PER_WORKSPACE})")
        state = mirror.agents[agent] = {}
    mirror.changed_agents.add(agent)
    return state


def set_mirror_cwd_node_id(mirror: WorkspaceMirror, agent: str | None, node_id: int) -> bool:
    """Record a working directory; True if it changed."""
    if mirror_cwd_node_id(mirror, agent) == int(node_id) and (agent is None or agent in mirror.agents):
        return False
    if agent is None:
        mirror.cwd_node_id = int(node_id)
        mirror.dirty_session = True
    else:
        agent_state(mirror, agent)["cwd"] = int(node_id)
    mirror.revision += 1
    return True


def active_workspace_mirror(workspace_id: int | None = None) -> WorkspaceMirror | None:
    mirror = getattr(runtime_state.active_workspace_context, "mirror", None)
    if not mirror:
        return None
    if workspace_id is not None and int(mirror.workspace_id) != int(workspace_id):
        return None
    return mirror


def active_workspace_tenant() -> str | None:
    tenant_key = getattr(runtime_state.active_workspace_context, "tenant_key", None)
    if tenant_key is None:
        mirror = active_workspace_mirror()
        if mirror:
            return str(mirror.tenant_key)
    return str(tenant_key) if tenant_key else None


def active_workspace_scope() -> str | None:
    scope_key = getattr(runtime_state.active_workspace_context, "scope_key", None)
    if scope_key is None:
        mirror = active_workspace_mirror()
        if mirror:
            return str(mirror.scope_key)
    return str(scope_key) if scope_key else None


def effective_tenant_key(explicit_tenant_key: str | None = None) -> str:
    settings = _settings()
    tenant_key = str(explicit_tenant_key or active_workspace_tenant() or "").strip()
    return tenant_key or settings.default_tenant_id


def workspace_scope_for_db(db: Session) -> str:
    settings = _settings()
    if db is None or not hasattr(db, "get_bind"):
        base = str(getattr(settings, "database_url", "") or "in-memory-db")
        return hashlib.sha1(base.encode("utf-8")).hexdigest()[:12]
    bind = db.get_bind()
    if bind is None:
        base = str(getattr(settings, "database_url", "") or "default-db")
    else:
        # Session.get_bind() can return a Connection. Connections from the same
        # engine address one target, including both spellings of in-memory SQLite.
        engine = getattr(bind, "engine", bind)
        url = engine.url
        if url.get_backend_name() == "sqlite" and url.database in (None, "", ":memory:"):
            from iruka_vfs.dependency_resolution import resolve_repository_backend

            # In the ephemeral profiles a bare sqlite:// is also used as a
            # placeholder while separate workers share the same Redis mirror.
            if url.database == ":memory:" or resolve_repository_backend() != "memory":
                return f"sqlite-memory-{id(engine)}"
        base = str(url.render_as_string(hide_password=True))
    return hashlib.sha1(base.encode("utf-8")).hexdigest()[:12]


def effective_workspace_scope(explicit_scope_key: str | None = None) -> str:
    scope_key = str(explicit_scope_key or active_workspace_scope() or "").strip()
    if scope_key:
        return scope_key
    settings = _settings()
    base = str(getattr(settings, "database_url", "") or "default-db")
    return hashlib.sha1(base.encode("utf-8")).hexdigest()[:12]
