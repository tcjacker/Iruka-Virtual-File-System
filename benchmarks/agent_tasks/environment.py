"""A fresh in-memory workspace per task, driven through the agent shell."""
from __future__ import annotations

import itertools
import shlex
from datetime import datetime
from types import SimpleNamespace
from typing import Any

_configured = False
_workspace_ids = itertools.count(1)
_engine = None
_session_factory = None


def _configure() -> None:
    """ephemeral-local profile: no Redis, no database server, nothing kept after close()."""
    global _configured, _engine, _session_factory
    if _configured:
        return
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session, sessionmaker
    from sqlalchemy.pool import StaticPool

    from iruka_vfs import build_profile_dependencies, configure_vfs_dependencies
    from iruka_vfs.sqlalchemy_models import Base

    _engine = create_engine(
        "sqlite+pysqlite://", future=True, connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(bind=_engine)
    _session_factory = sessionmaker(bind=_engine, autoflush=False, autocommit=False, class_=Session)
    settings = SimpleNamespace(
        default_tenant_id="benchmark",
        redis_key_namespace="benchmark",
        redis_url="",
        database_url="sqlite+pysqlite://",
    )
    configure_vfs_dependencies(build_profile_dependencies(settings=settings, runtime_profile="ephemeral-local"))
    _configured = True


def reset_configuration() -> None:
    """Forget the configured profile (tests reconfigure the library between classes)."""
    global _configured
    _configured = False


class Snapshot(dict):
    """Path -> content of every file, and in ``directories`` the path of every directory."""

    directories: tuple[str, ...] = ()


class TaskEnvironment:
    def __init__(
        self,
        files: dict[str, str],
        *,
        guidance: str = "full",
        directories: tuple[str, ...] = (),
        modified: dict[str, datetime] | None = None,
    ) -> None:
        _configure()
        from iruka_vfs import build_workspace_seed, create_workspace
        from iruka_vfs.sqlalchemy_models import VFSWorkspace

        workspace_id = next(_workspace_ids)
        key = f"benchmark:{workspace_id}"
        row = VFSWorkspace(id=workspace_id, tenant_id="benchmark", runtime_key=key, metadata_json={})
        seed = build_workspace_seed(runtime_key=key, tenant_id="benchmark", workspace_files=dict(files))
        self.guidance = guidance
        self._db = _session_factory()
        self._workspace = create_workspace(workspace=row, tenant_id="benchmark", workspace_seed=seed)
        self._workspace_id = workspace_id
        self._workspace.ensure(self._db)
        if directories:
            made = self.run("mkdir -p " + " ".join(shlex.quote(path) for path in directories))
            if made["exit_code"]:
                raise RuntimeError(f"cannot prepare the workspace: {made['stderr']}")
        if modified:
            self._set_modified(modified)

    def run(self, command: str) -> dict[str, Any]:
        return self._workspace.bash(self._db, command, guidance=self.guidance)

    def _transaction(self, execute):
        from iruka_vfs.mirror.mutation import execute_workspace_mirror_transaction

        return execute_workspace_mirror_transaction(self._workspace_id, tenant_key="benchmark", execute=execute)

    def _set_modified(self, modified: dict[str, datetime]) -> None:
        """No command sets a file's time, so the starting state is written to the mirror itself."""

        def apply(mirror, _ref) -> None:
            for path, moment in modified.items():
                mirror.nodes[mirror.path_to_id[path]].updated_at = moment

        self._transaction(apply)

    def snapshot(self) -> Snapshot:
        """Every file and directory under /workspace."""
        found = self._workspace.read_directory(self._db, "/workspace", recursive=True)
        snapshot = Snapshot({str(path): str(content) for path, content in found.items()})
        snapshot.directories = tuple(
            sorted(
                self._transaction(
                    lambda mirror, _ref: [
                        path
                        for path, node_id in mirror.path_to_id.items()
                        if mirror.nodes[node_id].node_type == "dir" and path.startswith("/workspace")
                    ]
                )
            )
        )
        return snapshot

    def close(self) -> None:
        try:
            self._workspace.close(self._db)
        finally:
            self._db.close()


def tool_result_text(result: dict[str, Any], *, guidance: str) -> str:
    """What the model is shown after a command.

    ``compact``: exit code, stdout, stderr, cwd. ``full`` adds the fields a host normally
    forwards: the workspace outline, the read-back hint and, after a failure, the path hint.
    """
    import json

    shown: dict[str, Any] = {
        "exit_code": result.get("exit_code"),
        "stdout": result.get("stdout", ""),
        "stderr": result.get("stderr", ""),
        "cwd": result.get("cwd", ""),
    }
    if guidance == "full":
        for key in ("workspace_outline", "verification_hint", "modified_paths"):
            if result.get(key):
                shown[key] = result[key]
        if result.get("exit_code") and result.get("discovery_hint"):
            shown["discovery_hint"] = result["discovery_hint"]
    return json.dumps(shown, ensure_ascii=False)
