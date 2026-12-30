"""Kill a real checkpoint process on either side of its SQL commit.

The observer never initializes the VFS. Both the interrupted writer and the next
caller run in fresh interpreters, sharing only the database and Redis.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import create_engine, event, select, text
from sqlalchemy.orm import Session, sessionmaker

from iruka_vfs import build_workspace_seed, configure_vfs_dependencies, create_workspace
from iruka_vfs.dependencies import VFSDependencies
from iruka_vfs.sqlalchemy_models import Base, VFSFileNode, VFSShellSession, VFSWorkspace
from tests.support import enforce_foreign_keys, without_background_checkpoints
from tests.test_pgsql_integration import _engine_with_search_path, _quote_ident


REDIS_URL = os.environ.get("VFS_TEST_REDIS_URL", "").strip()
POSTGRES_URL = os.environ.get("VFS_TEST_DATABASE_URL", "").strip()
CRASH_CODES = {"before_commit": 71, "after_commit": 72}
TENANT = "checkpoint-crash"


def _engine(url: str, schema: str):
    if schema:
        return _engine_with_search_path(url, schema)
    engine = create_engine(url)
    enforce_foreign_keys(engine)
    return engine


def _worker(stage: str, namespace: str, schema: str, workspace_id: int) -> None:
    from iruka_vfs.integrations.agent import shell
    from iruka_vfs.service_ops.state import get_workspace_state_store
    from iruka_vfs.workspace_mirror import workspace_scope_for_db

    url = os.environ["IRUKA_CRASH_DB_URL"]
    engine = _engine(url, schema)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    settings = SimpleNamespace(
        default_tenant_id=TENANT, database_url=url, redis_url=REDIS_URL, redis_key_namespace=namespace,
    )
    configure_vfs_dependencies(
        VFSDependencies(
            settings=settings, repository_backend="pgsql" if schema else "sqlalchemy", workspace_state_backend="redis"
        )
    )
    setup = ExitStack() if stage == "background" else without_background_checkpoints(sessions)
    with setup as stack, sessions() as db:
        # Keep command logging out of the fault window and the SQLite writer slot.
        stack.enter_context(patch.object(shell, "ensure_async_log_worker"))
        stack.enter_context(patch.object(shell, "enqueue_virtual_command_log"))
        row = db.get(VFSWorkspace, workspace_id)
        seed = build_workspace_seed(runtime_key=row.runtime_key, tenant_id=TENANT, workspace_files={})
        handle = create_workspace(workspace=row, workspace_seed=seed)
        handle.ensure(db, include_tree=False)
        db.commit()
        store = get_workspace_state_store()
        if stage in CRASH_CODES:
            handle.write(db, "new", "first")
            # A real worker has removed the queue entry before it starts
            # saving. Leave only the dirty set and the due time for recovery.
            ref = store.pop_checkpoint(timeout_seconds=1)
            if ref is None or ref.workspace_id != workspace_id:
                raise AssertionError("checkpoint was not scheduled")
            # Installed only after bootstrap. os._exit skips all Python cleanup,
            # including the SQL session's context manager and Redis lock release.
            event.listen(sessions, stage, lambda session: os._exit(CRASH_CODES[stage]))
            handle.flush(db)
            raise AssertionError(f"checkpoint never reached {stage}")

        expected = {"/workspace/new": "first"}
        if handle.read_directory(db, ".") != expected:
            raise AssertionError("the interrupted writer's change was missing before recovery")
        if stage in {"rename", "delete"}:
            command = "mv new moved" if stage == "rename" else "rm new"
            result = handle.bash(db, command, agent="editor")
            if result["exit_code"]:
                raise AssertionError(result["stderr"])
            expected = {}
            if stage == "rename":
                handle.append(db, "moved", "+second")
                expected["/workspace/moved"] = "first+second"
        if stage == "background":
            deadline = time.monotonic() + 10
            while True:
                state = store.peek_workspace(workspace_id, tenant_key=TENANT, scope_key=workspace_scope_for_db(db))
                if state is not None and not state.dirty:
                    break
                if time.monotonic() >= deadline:
                    raise AssertionError("background worker did not recover the lost queue entry")
                time.sleep(0.05)
        else:
            for attempt in (1, 2):
                if not handle.flush(db):
                    raise AssertionError(f"replaying the checkpoint failed on attempt {attempt}")
        if handle.read_directory(db, ".") != expected:
            raise AssertionError("recovery overwrote a later change")
    engine.dispose()


@unittest.skipUnless(REDIS_URL, "VFS_TEST_REDIS_URL is not set")
class CheckpointCrashIntegrationTest(unittest.TestCase):
    def setUp(self) -> None:
        import redis

        self.namespace = f"iruka-crash-{uuid.uuid4().hex}"
        self.client = redis.Redis.from_url(REDIS_URL, decode_responses=True, socket_timeout=5)
        self.addCleanup(self.client.close)
        self.addCleanup(self._clear_namespace)

    def _clear_namespace(self) -> None:
        keys = list(self.client.scan_iter(match=f"{self.namespace}:*"))
        if keys:
            self.client.delete(*keys)

    def _run_worker(self, stage: str, workspace_id: int) -> None:
        env = {
            **os.environ,
            "IRUKA_CRASH_DB_URL": self.url,
            "VFS_REDIS_LOCK_TIMEOUT_SECONDS": "1",
            "VFS_REDIS_LOCK_WAIT_SECONDS": "5",
            "VFS_CHECKPOINT_ORPHAN_SECONDS": "0.1",
        }
        result = subprocess.run(
            [
                sys.executable, "-m", "tests.test_checkpoint_crash_integration", stage,
                self.namespace, self.schema, str(workspace_id),
            ],
            cwd=Path(__file__).resolve().parents[1],
            env=env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(result.returncode, CRASH_CODES.get(stage, 0), result.stderr or result.stdout)

    def _files(self, workspace_id: int):
        with Session(self.engine) as db:
            return db.execute(
                select(VFSFileNode.id, VFSFileNode.name, VFSFileNode.content_text)
                .where(VFSFileNode.workspace_id == workspace_id, VFSFileNode.node_type == "file")
            ).all()

    def _exercise(self, url: str, schema: str = "") -> None:
        self.url, self.schema = url, schema
        self.engine = _engine(url, schema)
        self.addCleanup(self.engine.dispose)
        Base.metadata.create_all(self.engine)
        cases = [
            ("before_commit", "retry"),
            ("before_commit", "background"),
            ("after_commit", "retry"),
            ("after_commit", "background"),
            ("after_commit", "rename"),
            ("after_commit", "delete"),
        ]
        for workspace_id, (stage, recovery) in enumerate(cases, 1):
            with self.subTest(stage=stage, recovery=recovery):
                self._clear_namespace()
                with Session(self.engine) as db:
                    db.add(VFSWorkspace(id=workspace_id, tenant_id=TENANT, runtime_key=f"crash:{workspace_id}"))
                    db.commit()
                self._run_worker(stage, workspace_id)
                stored = self._files(workspace_id)
                committed = stage == "after_commit"
                self.assertEqual([row[1:] for row in stored], [("new", "first")] if committed else [])
                keys = list(self.client.scan_iter(match=f"{self.namespace}:*:workspace:{workspace_id}:mirror"))
                self.assertEqual(len(keys), 1)
                meta = json.loads(self.client.get(keys[0]))
                self.assertLess(meta["path_to_id"]["/workspace/new"], 0)
                self.assertTrue(meta["dirty_structure_node_ids"])
                self.assertEqual(self.client.ttl(keys[0]), -1)
                self.assertTrue(meta["pending_checkpoint_id"])
                with Session(self.engine) as db:
                    session = db.get(VFSShellSession, meta["session_id"])
                    self.assertEqual(session.env_json["PWD"], "/workspace")
                    receipt = session.env_json.get("_iruka_checkpoint_v1")
                    if committed:
                        self.assertEqual(receipt["id"], meta["pending_checkpoint_id"])
                    else:
                        self.assertEqual(receipt["id"], meta["committed_checkpoint_id"])
                        self.assertNotEqual(receipt["id"], meta["pending_checkpoint_id"])

                self._run_worker(recovery, workspace_id)
                saved = self._files(workspace_id)
                expected = {"rename": [("moved", "first+second")], "delete": []}
                self.assertEqual([row[1:] for row in saved], expected.get(recovery, [("new", "first")]))
                if stored and saved:
                    self.assertEqual(saved[0].id, stored[0].id)
                meta = json.loads(self.client.get(keys[0]))
                self.assertIsNone(meta.get("pending_checkpoint_id"))
                self.assertFalse(meta["dirty_structure_node_ids"] or meta["dirty_content_node_ids"])
                self.assertFalse(meta["deleted_node_ids"])
                for row in saved:
                    self.assertEqual(meta["path_to_id"][f"/workspace/{row.name}"], row.id)

    def test_sqlite_process_crashes(self) -> None:
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self._exercise(f"sqlite+pysqlite:///{folder}/crash.db")

    @unittest.skipUnless(POSTGRES_URL, "VFS_TEST_DATABASE_URL is not set")
    def test_postgres_process_crashes(self) -> None:
        schema = f"iruka_crash_{uuid.uuid4().hex}"
        admin = create_engine(POSTGRES_URL)
        self.addCleanup(admin.dispose)
        with admin.begin() as conn:
            conn.execute(text(f"CREATE SCHEMA {_quote_ident(schema)}"))

        def drop_schema():
            with admin.begin() as conn:
                conn.execute(text(f"DROP SCHEMA {_quote_ident(schema)} CASCADE"))

        self.addCleanup(drop_schema)
        self._exercise(POSTGRES_URL, schema)


if __name__ == "__main__" and "IRUKA_CRASH_DB_URL" in os.environ:
    _worker(sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4]))
