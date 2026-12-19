from __future__ import annotations

import tempfile
import time
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

import iruka_vfs
from iruka_vfs import build_workspace_seed, constants, create_workspace
from iruka_vfs.limits import WorkspaceLimitError
from iruka_vfs.sqlalchemy_models import Base, VFSFileNode, VFSShellCommand, VFSWorkspace
from tests import test_ephemeral_redis_flow as _redis_harness
from tests import test_workspace_converged_api as _converged
from tests import test_workspace_refresh as _persistent_harness
from tests.support import without_background_checkpoints


def _handle(workspace_id: int, files: dict[str, str] | None = None, *, row=None):
    key = f"runtime:hardening-{workspace_id}"
    workspace = row or VFSWorkspace(id=workspace_id, tenant_id="test-tenant", runtime_key=key, metadata_json={})
    seed = build_workspace_seed(
        runtime_key=key,
        tenant_id="test-tenant",
        workspace_files=files if files is not None else {"/workspace/files/demo.txt": "hello"},
    )
    return create_workspace(workspace=workspace, tenant_id="test-tenant", workspace_seed=seed)


class WorkspaceTotalLimitsTest(_converged.ConvergedApiTestBase):
    def test_node_limit_refuses_new_files_and_directories(self) -> None:
        handle = self._handle(1101)
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
            store = self.service_state.get_workspace_state_store()
            existing = len(store.get_workspace_mirror(1101, tenant_key="test-tenant").nodes)
            with patch.object(constants, "VFS_MAX_WORKSPACE_NODES", existing + 1):
                handle.write(db, "/workspace/files/one.txt", "1")
                with self.assertRaisesRegex(WorkspaceLimitError, "VFS_MAX_WORKSPACE_NODES"):
                    handle.write(db, "/workspace/files/two.txt", "2")
                # Changing a file that exists adds no node.
                handle.write(db, "/workspace/files/one.txt", "changed")
                result = handle.run(db, "mkdir /workspace/more")
                self.assertEqual(result["exit_code"], 1)
                self.assertIn("VFS_MAX_WORKSPACE_NODES", result["stderr"])
            self.assertEqual(handle.read_file(db, "/workspace/files/one.txt"), "changed")

    def test_byte_limit_refuses_growth_but_not_shrinking(self) -> None:
        handle = self._handle(1102, {"/workspace/files/demo.txt": "x" * 60})
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
            with patch.object(constants, "VFS_MAX_WORKSPACE_BYTES", 100):
                handle.write(db, "/workspace/files/a.txt", "y" * 40)
                with self.assertRaisesRegex(WorkspaceLimitError, "VFS_MAX_WORKSPACE_BYTES"):
                    handle.write(db, "/workspace/files/b.txt", "z")
                with self.assertRaisesRegex(WorkspaceLimitError, "VFS_MAX_WORKSPACE_BYTES"):
                    handle.append(db, "/workspace/files/a.txt", "more")
                result = handle.run(db, "echo grow >> /workspace/files/a.txt")
                self.assertEqual(result["exit_code"], 1)
                self.assertIn("VFS_MAX_WORKSPACE_BYTES", result["stderr"])
                # Making room is always allowed, and then there is room again.
                handle.write(db, "/workspace/files/demo.txt", "x" * 10)
                handle.write(db, "/workspace/files/b.txt", "z" * 50)
            self.assertEqual(handle.read_file(db, "/workspace/files/a.txt"), "y" * 40)

    def test_limits_can_be_switched_off(self) -> None:
        handle = self._handle(1103)
        with self.SessionLocal() as db, patch.object(constants, "VFS_MAX_WORKSPACE_NODES", 0), patch.object(
            constants, "VFS_MAX_WORKSPACE_BYTES", 0
        ):
            handle.write(db, "/workspace/a/b/c/d.txt", "x" * 1000)
            self.assertEqual(len(handle.read_file(db, "/workspace/a/b/c/d.txt")), 1000)


class DeadLetterTest(_converged.ConvergedApiTestBase):
    def _dead_letter(self, db, handle) -> None:
        """Do what the background worker does when every attempt to persist fails."""
        from iruka_vfs.mirror import checkpoint

        handle.write(db, "/workspace/files/demo.txt", "unsaved")
        workspace_ref = checkpoint.resolve_workspace_ref_for_flush(handle.workspace_id, tenant_key="test-tenant")
        for _ in range(int(checkpoint.VFS_CHECKPOINT_MAX_FAILURES)):
            checkpoint._record_checkpoint_failure(
                workspace_ref,
                reason="worker-exception",
                error_payload={"error_type": "OperationalError", "error_message": "database is down"},
            )

    def test_list_and_retry(self) -> None:
        handle = self._handle(1111)
        stack = without_background_checkpoints(self.SessionLocal)
        self.addCleanup(stack.close)
        repositories = self.dependency_resolution.resolve_vfs_repositories()
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
            self.assertTrue(handle.flush())
            self.assertEqual(iruka_vfs.list_dead_letter_workspaces(), [])

            self._dead_letter(db, handle)
            entries = iruka_vfs.list_dead_letter_workspaces()
            self.assertEqual(len(entries), 1)
            entry = entries[0]
            self.assertEqual(entry["workspace_id"], 1111)
            self.assertEqual(entry["tenant_id"], "test-tenant")
            self.assertEqual(entry["reason"], "worker-exception")
            self.assertEqual(entry["error_type"], "OperationalError")
            self.assertEqual(entry["error_message"], "database is down")
            self.assertEqual(entry["failure_count"], int(constants.VFS_CHECKPOINT_MAX_FAILURES))

            # Still failing: it stays listed and the new error is reported.
            with patch.object(type(repositories.node), "update_node_content", side_effect=RuntimeError("still down")):
                result = iruka_vfs.retry_dead_letter_workspace(1111)
            self.assertFalse(result["flushed"])
            self.assertEqual(result["error_type"], "RuntimeError")
            self.assertEqual(result["error_message"], "still down")
            self.assertEqual(len(iruka_vfs.list_dead_letter_workspaces()), 1)

            result = iruka_vfs.retry_dead_letter_workspace(1111, tenant_id="test-tenant", scope_key=entry["scope_key"])
            self.assertTrue(result["flushed"])
            self.assertEqual(iruka_vfs.list_dead_letter_workspaces(), [])
            stored = [
                node.content_text
                for node in repositories.node.list_workspace_nodes(db, 1111, "test-tenant")
                if node.name == "demo.txt"
            ]
            self.assertEqual(stored, ["unsaved"])

    def test_retry_of_a_healthy_workspace_is_refused(self) -> None:
        handle = self._handle(1112)
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
        with self.assertRaises(LookupError):
            iruka_vfs.retry_dead_letter_workspace(1112)

    def test_close_removes_the_dead_letter_entry(self) -> None:
        handle = self._handle(1113)
        stack = without_background_checkpoints(self.SessionLocal)
        self.addCleanup(stack.close)
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
            self._dead_letter(db, handle)
            self.assertEqual(len(iruka_vfs.list_dead_letter_workspaces()), 1)
            handle.close(db)
            self.assertEqual(iruka_vfs.list_dead_letter_workspaces(), [])


class RedisStoreHardeningTest(unittest.TestCase):
    """Runs against the in-memory fake Redis of the ephemeral-redis harness."""

    def setUp(self) -> None:
        _redis_harness.EphemeralRedisFlowTest.setUp(self)
        stack = without_background_checkpoints(self.SessionLocal)
        self.addCleanup(stack.close)

    def tearDown(self) -> None:
        _redis_harness.EphemeralRedisFlowTest.tearDown(self)

    def test_dead_letters_are_listed_from_redis(self) -> None:
        from iruka_vfs.mirror import checkpoint

        handle = _handle(1121)
        with self.SessionLocal() as db:
            handle.write(db, "/workspace/files/demo.txt", "unsaved")
            workspace_ref = checkpoint.resolve_workspace_ref_for_flush(1121, tenant_key="test-tenant")
            for _ in range(int(checkpoint.VFS_CHECKPOINT_MAX_FAILURES)):
                checkpoint._record_checkpoint_failure(
                    workspace_ref, reason="worker-exception", error_payload={"error_message": "boom"}
                )
            entries = iruka_vfs.list_dead_letter_workspaces()
            self.assertEqual([entry["workspace_id"] for entry in entries], [1121])
            self.assertEqual(entries[0]["scope_key"], workspace_ref.scope_key)
            self.assertTrue(iruka_vfs.retry_dead_letter_workspace(1121)["flushed"])
            self.assertEqual(iruka_vfs.list_dead_letter_workspaces(), [])
            handle.close(db)

    def test_failed_mirror_write_changes_nothing(self) -> None:
        from tests import support

        handle = _handle(1122)
        with self.SessionLocal() as db:
            handle.write(db, "/workspace/files/demo.txt", "before")
            self.assertTrue(handle.flush())
            snapshot = dict(self.redis_client.store)
            with patch.object(support._InMemoryPipeline, "execute", side_effect=ConnectionError("redis went away")):
                with self.assertRaises(ConnectionError):
                    handle.write(db, "/workspace/notes/new.md", "after")
            # Not one of the mirror keys was touched: there is no half-written mirror.
            self.assertEqual(dict(self.redis_client.store), snapshot)
            self.assertEqual(handle.read_file(db, "/workspace/files/demo.txt"), "before")
            self.assertNotIn("/workspace/notes", str(handle.file_tree(db)))
            handle.close(db)

    def test_write_is_refused_when_the_lock_has_expired(self) -> None:
        from redis.exceptions import LockNotOwnedError

        from iruka_vfs.mirror.mutation import WorkspaceLockLostError

        handle = _handle(1123)
        with self.SessionLocal() as db:
            handle.write(db, "/workspace/files/demo.txt", "before")
            store = self.service_state.get_workspace_state_store()
            real_lock = store.workspace_lock

            def expiring_lock(*args, **kwargs):
                lock = real_lock(*args, **kwargs)

                def reacquire():
                    raise LockNotOwnedError("Cannot reacquire a lock that's no longer owned")

                lock.reacquire = reacquire
                return lock

            with patch.object(store, "workspace_lock", expiring_lock):
                with self.assertRaisesRegex(WorkspaceLockLostError, "VFS_REDIS_LOCK_TIMEOUT_SECONDS"):
                    handle.write(db, "/workspace/files/demo.txt", "after")
            self.assertEqual(handle.read_file(db, "/workspace/files/demo.txt"), "before")
            handle.close(db)


class TwoDatabasesTest(unittest.TestCase):
    """One process, two databases: each workspace is persisted to its own."""

    def setUp(self) -> None:
        _persistent_harness.WorkspaceRefreshTest.setUp(self)
        # Two real files: different URLs are what tells two databases apart, and each
        # session gets a connection of its own, as it would with PostgreSQL.
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.engine.dispose()
        self.engine, self.SessionLocal = self._database("first.db")
        self.other_engine, self.OtherSession = self._database("second.db")

    def _database(self, name: str):
        engine = create_engine(
            f"sqlite+pysqlite:///{self._directory.name}/{name}",
            future=True,
            connect_args={"check_same_thread": False},
        )
        with engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA journal_mode=WAL")
        Base.metadata.create_all(bind=engine)
        return engine, sessionmaker(bind=engine, autoflush=False, autocommit=False, class_=Session)

    def tearDown(self) -> None:
        self.other_engine.dispose()
        _persistent_harness.WorkspaceRefreshTest.tearDown(self)

    def _workspace(self, db, workspace_id: int, text: str):
        row = VFSWorkspace(
            id=workspace_id, tenant_id="test-tenant", runtime_key=f"runtime:two-db-{workspace_id}", metadata_json={}
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        handle = _handle(workspace_id, {"/workspace/files/demo.txt": text}, row=row)
        # SQLite has one writer per file. Bootstrap writes through the request session,
        # so end that transaction before the background writers need the file.
        handle.ensure(db, include_tree=False)
        db.commit()
        return handle

    @staticmethod
    def _files(db, workspace_id: int) -> dict[str, str]:
        rows = db.scalars(
            select(VFSFileNode).where(VFSFileNode.workspace_id == workspace_id, VFSFileNode.node_type == "file")
        )
        return {row.name: row.content_text for row in rows}

    @staticmethod
    def _wait_for_commands(db, expected: int) -> list[str]:
        deadline = time.time() + 3.0
        commands: list[str] = []
        while time.time() < deadline:
            db.rollback()
            commands = [row.raw_cmd for row in db.scalars(select(VFSShellCommand))]
            if len(commands) >= expected:
                break
            time.sleep(0.05)
        return commands

    def test_checkpoints_and_command_logs_go_to_the_right_database(self) -> None:
        with self.SessionLocal() as first_db, self.OtherSession() as second_db:
            first = self._workspace(first_db, 11, "first")
            second = self._workspace(second_db, 22, "second")
            first.run(first_db, "echo one > /workspace/files/first.txt")
            second.run(second_db, "echo two > /workspace/files/second.txt")
            self.assertTrue(first.flush())
            self.assertTrue(second.flush())
            first_db.rollback()
            second_db.rollback()

            self.assertEqual(self._files(first_db, 11), {"demo.txt": "first", "first.txt": "one"})
            self.assertEqual(self._files(second_db, 22), {"demo.txt": "second", "second.txt": "two"})
            self.assertEqual(self._files(first_db, 22), {})
            self.assertEqual(self._files(second_db, 11), {})

            self.assertEqual(self._wait_for_commands(first_db, 1), ["echo one > /workspace/files/first.txt"])
            self.assertEqual(self._wait_for_commands(second_db, 1), ["echo two > /workspace/files/second.txt"])
            first.close(first_db)
            second.close(second_db)


if __name__ == "__main__":
    unittest.main()
