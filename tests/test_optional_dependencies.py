from __future__ import annotations

import subprocess
import sys
import textwrap
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

_WITHOUT_REDIS = """
import sys
sys.modules["redis"] = None  # makes "import redis" raise ImportError

from types import SimpleNamespace
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

import iruka_vfs
from iruka_vfs import build_profile_dependencies, build_workspace_seed, configure_vfs_dependencies, create_workspace
from iruka_vfs.sqlalchemy_models import Base, VFSWorkspace

settings = SimpleNamespace(
    default_tenant_id="t", redis_key_namespace="n", redis_url="redis://localhost:6379/0", database_url="sqlite://"
)
engine = create_engine("sqlite+pysqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(bind=engine)
SessionLocal = sessionmaker(bind=engine, class_=Session)

configure_vfs_dependencies(build_profile_dependencies(settings=settings, runtime_profile="ephemeral-local"))
row = VFSWorkspace(id=1, tenant_id="t", runtime_key="k", metadata_json={})
workspace = create_workspace(
    workspace=row,
    tenant_id="t",
    workspace_seed=build_workspace_seed(runtime_key="k", tenant_id="t", workspace_files={"/workspace/a.txt": "hello"}),
)
with SessionLocal() as db:
    assert workspace.run(db, "cat /workspace/a.txt")["stdout"] == "hello"
    workspace.write(db, "/workspace/b.txt", "world")
    assert workspace.flush()
    workspace.close(db)

configure_vfs_dependencies(build_profile_dependencies(settings=settings, runtime_profile="ephemeral-redis"))
row = VFSWorkspace(id=2, tenant_id="t", runtime_key="k2", metadata_json={})
workspace = create_workspace(
    workspace=row, tenant_id="t", workspace_seed=build_workspace_seed(runtime_key="k2", tenant_id="t", workspace_files={})
)
with SessionLocal() as db:
    try:
        workspace.ensure(db)
    except RuntimeError as exc:
        assert "iruka-vfs[redis]" in str(exc), exc
    else:
        raise AssertionError("a Redis profile without the redis package should say how to install it")
assert "redis" not in {name for name, module in sys.modules.items() if module is not None}
print("ok")
"""


class OptionalRedisTest(unittest.TestCase):
    def test_local_profile_works_without_the_redis_package(self) -> None:
        result = subprocess.run(
            [sys.executable, "-W", "ignore", "-c", textwrap.dedent(_WITHOUT_REDIS)],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        self.assertEqual(result.stdout.strip(), "ok")


if __name__ == "__main__":
    unittest.main()
