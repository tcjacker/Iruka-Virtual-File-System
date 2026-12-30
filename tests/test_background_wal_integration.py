"""Process crashes on both sides of the SQL commit that records a command."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import create_engine, event, select, text
from sqlalchemy.orm import Session, sessionmaker

from iruka_vfs import (
    VFSDependencies, WorkspaceDurabilityError, build_workspace_seed,
    configure_vfs_dependencies, create_workspace,
)
from iruka_vfs.sqlalchemy_models import (
    Base,
    VFSBackgroundNode,
    VFSBackgroundWrite,
    VFSChangeEvent,
    VFSFileNode,
    VFSShellCommand,
    VFSShellSession,
    VFSWorkspace,
)
from tests.support import without_background_checkpoints
from tests.test_checkpoint_crash_integration import POSTGRES_URL, REDIS_URL, _engine
from tests.test_pgsql_integration import _quote_ident


TENANT = "background-recovery"
FILE = "/workspace/draft/note"
COMMAND = "cd draft && echo shell >> note && cat note"
BODIES = ["first\n", "first\nsecond\n", "first\nsecond\nshell\n"]
EXIT = {"before_commit": 81, "after_commit": 82, "acknowledged": 83}


def _worker(stage, namespace, schema, workspace_id, mode):
    from iruka_vfs.integrations.agent import shell

    url = os.environ["IRUKA_WAL_TEST_URL"]
    engine = _engine(url, schema)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    settings = SimpleNamespace(
        default_tenant_id=TENANT, database_url=url, redis_url=REDIS_URL, redis_key_namespace=namespace,
    )
    # Exercise the actual default rather than explicitly selecting background.
    options = {"durability": "sync"} if mode == "sync" else {}
    configure_vfs_dependencies(VFSDependencies(
        settings=settings, repository_backend="pgsql" if schema else "sqlalchemy", **options,
    ))
    check = unittest.TestCase()
    with without_background_checkpoints(sessions) as stack, sessions() as db:
        if schema:
            # Exercise split recovery rows on PostgreSQL and legacy inline
            # rows on SQLite with the same process-death scenarios.
            stack.enter_context(patch("iruka_vfs.mirror.background._INLINE_NODE_LIMIT", 0))
        stack.enter_context(patch.object(shell, "ensure_async_log_worker"))
        stack.enter_context(patch.object(shell, "enqueue_virtual_command_log"))
        row = db.get(VFSWorkspace, int(workspace_id))
        seed = build_workspace_seed(runtime_key=row.runtime_key, tenant_id=TENANT, workspace_files={})
        work = create_workspace(workspace=row, workspace_seed=seed)
        work.ensure(db, include_tree=False)
        db.commit()

        if stage == "prune":
            with patch("iruka_vfs.constants.VFS_COMMAND_LOG_MAX_ENTRIES", 2):
                result = work.bash(db, "cat missing")
                check.assertNotEqual(result["exit_code"], 0)
                with sessions() as observer:
                    logs = observer.scalars(select(VFSShellCommand).where(
                        VFSShellCommand.session_id == result["session_id"]
                    ).order_by(VFSShellCommand.id)).all()
                    check.assertEqual([r.raw_cmd for r in logs], ["pwd", "cat missing"])
                    check.assertEqual(logs[-1].id, result["command_id"])
            print("true")
            return
        if stage == "before_commit" and schema and mode == "background":
            # Escaped JSON can represent values that a later PostgreSQL
            # checkpoint could never put into VARCHAR(255) or TEXT.
            for name, body in (("x" * 256, "long"), ("invalid", "nul\0byte")):
                with check.assertRaises(WorkspaceDurabilityError) as invalid:
                    work.write(db, name, body)
                check.assertIs(invalid.exception.committed, False)
            with check.assertRaisesRegex(WorkspaceDurabilityError, "historical file contents"):
                work.bash(db, r"printf 'before\0' > temp && echo after >| temp")
            check.assertEqual(work.read_changes(db), [])
        if stage in {"before_commit", "acknowledged"}:
            check.assertEqual(work.write(db, FILE, BODIES[0])["version"], 1)
            check.assertEqual(work.append(db, FILE, "second\n")["version"], 2)
        if stage in EXIT:
            # A retry after the uncommitted attempt must see the first two
            # acknowledged host edits, even though the Redis namespace was lost.
            check.assertEqual(work.read_file(db, FILE), BODIES[1])
            if stage in {"before_commit", "after_commit"}:
                event.listen(Session, stage, lambda _: os._exit(EXIT[stage]))
            result = work.bash(db, COMMAND, agent="writer")
            check.assertEqual(stage, "acknowledged", "command never reached its SQL commit hook")
            check.assertEqual(result["exit_code"], 0, result["stderr"])
            check.assertGreater(result["command_id"], 0)
            print(result["command_id"], flush=True)
            os._exit(EXIT[stage])  # no close, flush, worker or shutdown hook

        check.assertIn(stage, ("recover", "reopen"))
        check.assertEqual(work.read_directory(db, "."), {FILE: BODIES[-1]})
        history = work.history(db, FILE, include_content=True)
        check.assertEqual(
            [(item["version"], item["content"]) for item in history],
            list(enumerate(BODIES, 1))[::-1],
        )
        changes = work.read_changes(db)
        check.assertEqual([item["version"] for item in changes if item["path"] == FILE], [1, 2, 3])
        result = work.bash(db, "pwd", agent="writer")
        check.assertEqual((result["exit_code"], result["stdout"]), (0, "/workspace/draft"))
        check.assertGreater(result["command_id"], 0)
        check.assertEqual(result["modified_paths"], [FILE])
        if stage == "recover" and mode == "background":
            with sessions() as observer:
                check.assertIsNone(observer.scalar(select(VFSFileNode.id).where(
                    VFSFileNode.workspace_id == row.id, VFSFileNode.node_type == "file",
                )))
        check.assertTrue(work.flush(db))
        check.assertTrue(work.flush(db))
        check.assertEqual(work.read_changes(db), changes)
        print(json.dumps([item["event_id"] for item in changes]))
    engine.dispose()


@unittest.skipUnless(REDIS_URL, "VFS_TEST_REDIS_URL is not set")
class BackgroundWalIntegrationTest(unittest.TestCase):
    def setUp(self):
        import redis

        self.namespace = f"iruka-wal-{uuid4().hex}"
        self.client = redis.Redis.from_url(REDIS_URL, socket_timeout=5)
        self.addCleanup(self.client.close)
        self.addCleanup(self._lose_redis)

    def _lose_redis(self):
        keys = list(self.client.scan_iter(match=f"{self.namespace}:*"))
        if keys:
            self.client.delete(*keys)

    def _run_worker(self, stage):
        result = subprocess.run(
            [sys.executable, "-m", "tests.test_background_wal_integration", stage, self.namespace,
             self.schema, str(self.workspace_id), self.mode],
            cwd=Path(__file__).resolve().parents[1],
            env={
                **os.environ, "IRUKA_WAL_TEST_URL": self.url, "VFS_ASYNC_COMMAND_LOGGING": "1",
                "VFS_REDIS_LOCK_TIMEOUT_SECONDS": "1", "VFS_REDIS_LOCK_WAIT_SECONDS": "5",
                "VFS_REDIS_SHARD_MIN_NODES": "1" if self.schema else "4096",
                "VFS_CHANGE_JOURNAL_MAX_EVENTS": "1000",
            },
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(result.returncode, EXIT.get(stage, 0), result.stderr or result.stdout)
        return json.loads(result.stdout) if result.stdout else None

    def _observe(self, *, version, recoveries=0):
        # This independent observer never calls the VFS and cannot repair a
        # missing command, duplicate event or prematurely applied file update.
        with Session(self.engine) as db:
            files = db.execute(select(VFSFileNode.content_text, VFSFileNode.version_no).where(
                VFSFileNode.workspace_id == self.workspace_id, VFSFileNode.node_type == "file",
            )).all()
            visible = recoveries > 0 or self.mode == "sync"
            self.assertEqual(files, [(BODIES[version - 1], version)] if visible else [])
            pending = db.get(VFSBackgroundWrite, (self.workspace_id, TENANT))
            self.assertEqual(pending is None, visible)
            split = db.scalar(select(VFSBackgroundNode.node_id).where(
                VFSBackgroundNode.workspace_id == self.workspace_id,
            ))
            self.assertEqual(split is not None, bool(self.schema) and not visible)
            events = db.scalars(select(VFSChangeEvent).where(
                VFSChangeEvent.workspace_id == self.workspace_id,
            ).order_by(VFSChangeEvent.sequence)).all()
            self.assertEqual([e.sequence for e in events], list(range(1, len(events) + 1)))
            self.assertEqual(
                [e.payload["version"] for e in events if e.payload["path"] == FILE],
                list(range(1, version + 1)),
            )
            commands = db.scalars(select(VFSShellCommand).join(VFSShellSession).where(
                VFSShellSession.workspace_id == self.workspace_id,
            ).order_by(VFSShellCommand.id)).all()
            self.assertEqual(
                [log.raw_cmd for log in commands],
                [COMMAND] + ["pwd"] * recoveries if version == 3 else [],
            )
            if commands:
                log = commands[0]
                self.assertGreater(log.id, 0)
                self.assertEqual((log.exit_code, log.parsed_json["agent"]), (0, "writer"))
                self.assertEqual(log.stdout_text, BODIES[-1])
                return log.id, [e.event_id for e in events]

    def _exercise(self, url, schema=""):
        self.url, self.schema = url, schema
        self.engine = _engine(url, schema)
        self.addCleanup(self.engine.dispose)
        Base.metadata.create_all(self.engine)
        cases = [("background", "acknowledged"), ("background", "after_commit"), ("sync", "after_commit")]
        for self.workspace_id, (self.mode, stage) in enumerate(cases, 1):
            with self.subTest(mode=self.mode, stage=stage):
                self._lose_redis()
                with Session(self.engine) as db:
                    db.add(VFSWorkspace(id=self.workspace_id, tenant_id=TENANT, runtime_key=f"wal-{self.workspace_id}"))
                    db.commit()
                if stage == "after_commit":
                    self._run_worker("before_commit")
                    self._observe(version=2)
                    self._lose_redis()
                returned_id = self._run_worker(stage)
                log_id, events = self._observe(version=3)
                if stage == "acknowledged":
                    self.assertEqual(returned_id, log_id)
                    self._lose_redis()
                # Otherwise leave the stale mirror and crashed writer's lock
                # untouched. The new process must distinguish them from SQL.
                self.assertEqual(self._run_worker("recover"), events)
                self.assertEqual(self._observe(version=3, recoveries=1), (log_id, events))
                self._lose_redis()
                self.assertEqual(self._run_worker("reopen"), events)
                self.assertEqual(self._observe(version=3, recoveries=2), (log_id, events))
                self.assertTrue(self._run_worker("prune"))

    def test_sqlite_command_crashes_and_cache_loss(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self._exercise(f"sqlite+pysqlite:///{folder}/wal.db")

    @unittest.skipUnless(POSTGRES_URL, "VFS_TEST_DATABASE_URL is not set")
    def test_postgres_command_crashes_and_sharded_cache_loss(self):
        schema = f"iruka_wal_{uuid4().hex}"
        admin = create_engine(POSTGRES_URL)
        self.addCleanup(admin.dispose)
        with admin.begin() as connection:
            connection.execute(text(f"CREATE SCHEMA {_quote_ident(schema)}"))

        def drop_schema():
            with admin.begin() as connection:
                connection.execute(text(f"DROP SCHEMA {_quote_ident(schema)} CASCADE"))

        self.addCleanup(drop_schema)
        self._exercise(POSTGRES_URL, schema)


if __name__ == "__main__" and "IRUKA_WAL_TEST_URL" in os.environ:
    _worker(*sys.argv[1:])
