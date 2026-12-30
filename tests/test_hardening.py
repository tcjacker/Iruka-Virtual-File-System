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
from tests.support import enforce_foreign_keys, without_background_checkpoints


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
    def test_plain_and_bulk_bootstrap_validate_the_entire_seed_before_writing(self) -> None:
        repositories = self.dependency_resolution.resolve_vfs_repositories()
        with self.SessionLocal() as db:
            for method in ("ensure", "bootstrap_snapshot"):
                for setting, value in (("VFS_MAX_FILE_BYTES", 3), ("VFS_MAX_WORKSPACE_BYTES", 6), ("VFS_MAX_WORKSPACE_NODES", 4)):
                    handle = self._handle(1106, {"a": "汉", "docs/b": "💻"})
                    with self.subTest(method=method, setting=setting), patch.object(constants, setting, value):
                        with self.assertRaisesRegex(WorkspaceLimitError, setting):
                            getattr(handle, method)(db, include_tree=False)
                        self.assertEqual(repositories.node.list_workspace_nodes(db, 1106, "test-tenant"), [])

    def test_workspace_bytes_count_utf8_on_create_and_replace(self) -> None:
        handle = self._handle(1104, {"/workspace/a": "abcd"})
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
            with patch.object(constants, "VFS_MAX_WORKSPACE_BYTES", 5):
                with self.assertRaises(WorkspaceLimitError):
                    handle.write(db, "b", "好")
                with self.assertRaises(WorkspaceLimitError):
                    handle.write(db, "a", "你好")  # fewer characters, more bytes
                self.assertEqual(handle.read_directory(db, "."), {"/workspace/a": "abcd"})
                handle.write(db, "a", "😺a")
                with self.assertRaises(WorkspaceLimitError):
                    handle.edit(db, "a", "a", "文")
            with patch.object(constants, "VFS_MAX_WORKSPACE_BYTES", 1):
                handle.write(db, "a", "abcd")  # shrink while over the new limit
                self.assertEqual(handle.read_file(db, "a"), "abcd")

    def test_host_write_can_replace_an_existing_root_file_with_a_namesake(self) -> None:
        handle = self._handle(1105, {"a": "original", "sub/a": "keep"})
        with self.SessionLocal() as db:
            self.assertFalse(handle.write(db, "a", "updated")["created"])
            self.assertEqual(handle.read_directory(db, "."), {"/workspace/a": "updated", "/workspace/sub/a": "keep"})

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


class BlockedCheckpointTest(_converged.ConvergedApiTestBase):
    """A checkpoint that another open transaction blocks is retried without being counted."""

    def _blocked_error(self):
        class _Driver(Exception):
            sqlstate = "55P03"  # a request holds a lock on the row and the wait ran out

        from sqlalchemy.exc import OperationalError

        return OperationalError("UPDATE virtual_file_nodes ...", {}, _Driver("lock timeout"))

    def _failing_flush(self, handle, error):
        from iruka_vfs.mirror import checkpoint
        from iruka_vfs.service_ops.state import get_workspace_state_store

        store = get_workspace_state_store()
        ref = checkpoint.resolve_workspace_ref_for_flush(handle.workspace_id, tenant_key="test-tenant")
        repositories = checkpoint.resolve_vfs_repositories()
        with patch.object(type(repositories.node), "update_node_content", side_effect=error), self.assertLogs(
            "iruka_vfs.mirror.checkpoint", level="WARNING"
        ):
            for _ in range(int(checkpoint.VFS_CHECKPOINT_MAX_FAILURES) + 3):
                ok, more = checkpoint.run_checkpoint_cycle(ref)
                self.assertFalse(ok)
                self.assertTrue(more)  # a failed write leaves the changes unsaved
                checkpoint._after_cycle(store, ref, ok=ok, has_more_dirty=more)  # as the worker does
        return store, ref

    def test_blocked_checkpoints_do_not_reach_the_dead_letter_set(self) -> None:
        handle = self._handle(1151)
        stack = without_background_checkpoints(self.SessionLocal)
        self.addCleanup(stack.close)
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
            handle.write(db, "/workspace/files/demo.txt", "unsaved")
            store, ref = self._failing_flush(handle, self._blocked_error())
            self.assertEqual(iruka_vfs.list_dead_letter_workspaces(), [])
            self.assertIsNotNone(store.get_checkpoint_due_at(ref))  # still scheduled
            first_blocked = store.get_error_payload(ref)["blocked_since"]
            self.assertLessEqual(first_blocked, time.time())
            # Once the other transaction is gone the next attempt goes through and clears the mark.
            self.assertTrue(handle.flush())
            self.assertIsNone(store.get_error_payload(ref))

    def test_a_worker_does_not_retry_back_to_back_with_one_that_just_failed(self) -> None:
        from iruka_vfs.mirror import checkpoint
        from iruka_vfs.service_ops.state import get_workspace_state_store

        handle = self._handle(1154)
        stack = without_background_checkpoints(self.SessionLocal)
        self.addCleanup(stack.close)
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
            handle.write(db, "/workspace/files/demo.txt", "unsaved")
            store = get_workspace_state_store()
            ref = checkpoint.resolve_workspace_ref_for_flush(1154, tenant_key="test-tenant")
            repositories = checkpoint.resolve_vfs_repositories()
            with patch.object(
                type(repositories.node), "update_node_content", side_effect=self._blocked_error()
            ), self.assertLogs("iruka_vfs.mirror.checkpoint", level="WARNING"):
                self.assertEqual(checkpoint.run_checkpoint_cycle(ref), (False, True))
            # A second worker that was waiting for the workspace lock gets it now. Each try
            # holds the lock while it waits for the database, so two in a row would keep
            # requests out of the workspace for twice as long.
            with self.assertRaises(checkpoint.CheckpointNotDue):
                checkpoint.run_checkpoint_cycle(ref, only_if_due=True)
            self.assertTrue(store.peek_workspace(1154, tenant_key="test-tenant").dirty)
            # An explicit flush is not held back.
            self.assertTrue(handle.flush())
            self.assertEqual(checkpoint.run_checkpoint_cycle(ref, only_if_due=True), (True, False))

    def test_a_block_that_outlasts_the_grace_period_is_counted(self) -> None:
        handle = self._handle(1152)
        stack = without_background_checkpoints(self.SessionLocal)
        self.addCleanup(stack.close)
        with self.SessionLocal() as db, patch.object(constants, "VFS_CHECKPOINT_BLOCKED_GRACE_SECONDS", 0.0):
            handle.ensure(db, include_tree=False)
            handle.write(db, "/workspace/files/demo.txt", "unsaved")
            self._failing_flush(handle, self._blocked_error())
            self.assertEqual([entry["workspace_id"] for entry in iruka_vfs.list_dead_letter_workspaces()], [1152])
            self.assertTrue(iruka_vfs.retry_dead_letter_workspace(1152)["flushed"])

    def test_a_dead_lettered_workspace_is_retried_and_leaves_the_list_once_saved(self) -> None:
        from iruka_vfs.mirror import checkpoint

        handle = self._handle(1155)
        stack = without_background_checkpoints(self.SessionLocal)
        self.addCleanup(stack.close)
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
            handle.write(db, "/workspace/files/demo.txt", "unsaved")
            store, ref = self._failing_flush(handle, RuntimeError("database is down"))
            self.assertEqual([entry["auto_retries"] for entry in iruka_vfs.list_dead_letter_workspaces()], [0])
            # Just dead-lettered: the worker leaves it alone until the interval has passed.
            checkpoint._retry_dead_letters(store)
            self.assertEqual([entry["auto_retries"] for entry in iruka_vfs.list_dead_letter_workspaces()], [0])

            def a_minute_later() -> None:
                payload = dict(store.get_dead_letter_payload(ref))
                payload["retried_at"] = time.time() - 61
                store.set_dead_letter_payload(ref, payload)

            # The database is still down: tried once more, still listed.
            a_minute_later()
            repositories = checkpoint.resolve_vfs_repositories()
            with patch.object(
                type(repositories.node), "update_node_content", side_effect=RuntimeError("database is down")
            ):
                checkpoint._retry_dead_letters(store)
            self.assertEqual([entry["auto_retries"] for entry in iruka_vfs.list_dead_letter_workspaces()], [1])
            # It is back: saved without anybody calling retry_dead_letter_workspace().
            a_minute_later()
            with self.assertLogs("iruka_vfs.mirror.checkpoint", level="WARNING"):
                checkpoint._retry_dead_letters(store)
            self.assertEqual(iruka_vfs.list_dead_letter_workspaces(), [])
            self.assertFalse(store.peek_workspace(1155, tenant_key="test-tenant").dirty)
            # And background checkpoints work again for later changes.
            handle.write(db, "/workspace/files/demo.txt", "later")
            self.assertIsNotNone(store.get_checkpoint_due_at(ref))
            # Switched off: only the explicit call retries.
            store, ref = self._failing_flush(handle, RuntimeError("database is down"))
            a_minute_later()
            with patch.object(constants, "VFS_CHECKPOINT_DEAD_LETTER_RETRY_SECONDS", 0.0):
                checkpoint._retry_dead_letters(store)
            self.assertEqual([entry["workspace_id"] for entry in iruka_vfs.list_dead_letter_workspaces()], [1155])
            self.assertTrue(iruka_vfs.retry_dead_letter_workspace(1155)["flushed"])

    def test_other_failures_are_counted_at_once(self) -> None:
        handle = self._handle(1153)
        stack = without_background_checkpoints(self.SessionLocal)
        self.addCleanup(stack.close)
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
            handle.write(db, "/workspace/files/demo.txt", "unsaved")
            self._failing_flush(handle, RuntimeError("database is down"))
            self.assertEqual([entry["workspace_id"] for entry in iruka_vfs.list_dead_letter_workspaces()], [1153])
            self.assertTrue(iruka_vfs.retry_dead_letter_workspace(1153)["flushed"])


class RedisStoreHardeningTest(unittest.TestCase):
    """Runs against the in-memory fake Redis of the ephemeral-redis harness."""

    def setUp(self) -> None:
        _redis_harness.EphemeralRedisFlowTest.setUp(self)
        stack = without_background_checkpoints(self.SessionLocal)
        self.addCleanup(stack.close)

    def tearDown(self) -> None:
        _redis_harness.EphemeralRedisFlowTest.tearDown(self)

    def test_deletes_survive_a_content_delta_and_checkpoint(self) -> None:
        handle = _handle(1132, {"x": "old", "y": "remove"})
        with self.SessionLocal() as db:
            result = handle.bash(db, "echo new >| x && rm y")
            self.assertEqual(result["exit_code"], 0, result["stderr"])
            self.assertTrue(handle.flush())
            self.assertEqual(handle.read_directory(db, "."), {"/workspace/x": "new\n"})
            result = handle.bash(db, "touch temp && echo newer >| x && rm temp")
            self.assertEqual(result["exit_code"], 0, result["stderr"])
            self.assertTrue(handle.flush())
            self.assertEqual(handle.read_directory(db, "."), {"/workspace/x": "newer\n"})
            handle.close(db)

    def test_a_checkpoint_whose_queue_entry_was_lost_is_put_back(self) -> None:
        from iruka_vfs.mirror import checkpoint
        from iruka_vfs.mirror.keys import workspace_due_key, workspace_queue_key
        from iruka_vfs.service_ops.state import get_workspace_state_store
        from iruka_vfs.workspace_state_store import RedisWorkspaceStateStore, _workspace_ref_from_token
        from tests.support import InMemoryRedis

        handle = _handle(1127)
        with self.SessionLocal() as db:
            handle.write(db, "/workspace/files/demo.txt", "unsaved")
            ref = checkpoint.resolve_workspace_ref_for_flush(1127, tenant_key="test-tenant")
            mirror = get_workspace_state_store().load_workspace_mirror(ref)
            handle.close(db)

        # A Redis of its own, so no worker of this test run takes entries out of the queue.
        client = InMemoryRedis()
        store = RedisWorkspaceStateStore(redis_client_factory=lambda: client)

        def queued() -> list:
            return [_workspace_ref_from_token(token) for token in client.queues.get(workspace_queue_key(), ())]

        store.set_workspace_mirror(mirror)
        self.assertEqual(queued(), [ref])
        # A worker took the workspace out of the queue and its process died before saving.
        self.assertEqual(store.pop_checkpoint(timeout_seconds=1), ref)
        store.set_workspace_mirror(mirror)  # a later write: still "enqueued", so nothing is added
        self.assertEqual(queued(), [])
        # Not yet overdue: left alone.
        self.assertEqual(store.requeue_overdue_checkpoints(overdue_seconds=15), 0)
        self.assertEqual(queued(), [])
        # A minute later it is: any worker puts it back.
        due_key = workspace_due_key(store._base_key(ref))
        client.set(due_key, str(time.time() - 60))
        self.assertEqual(store.requeue_overdue_checkpoints(overdue_seconds=15), 1)
        self.assertEqual(queued(), [ref])
        self.assertEqual(store.requeue_overdue_checkpoints(overdue_seconds=15), 0)  # once, not on every look
        # A dead-lettered workspace waits for an explicit retry, and a saved one needs nothing.
        client.queues[workspace_queue_key()].clear()
        client.set(due_key, str(time.time() - 60))
        store.set_dead_letter_payload(ref, {"error_message": "gave up"})
        self.assertEqual(store.requeue_overdue_checkpoints(overdue_seconds=15), 0)
        store.clear_dead_letter_payload(ref)
        store.clear_workspace_dirty(ref)
        self.assertEqual(store.requeue_overdue_checkpoints(overdue_seconds=15), 0)
        self.assertEqual(queued(), [])

    def test_a_checkpoint_in_several_batches_keeps_the_stored_mirror_whole(self) -> None:
        from iruka_vfs.mirror import checkpoint
        from iruka_vfs.service_ops.state import get_workspace_state_store

        store = get_workspace_state_store()
        files = {f"/workspace/files/f{index}.md": f"old {index}" for index in range(6)}
        row = VFSWorkspace(id=1129, tenant_id="test-tenant", runtime_key="runtime:batches", metadata_json={})
        seed = build_workspace_seed(runtime_key="runtime:batches", tenant_id="test-tenant", workspace_files=files)
        handle = create_workspace(workspace=row, tenant_id="test-tenant", workspace_seed=seed)
        with self.SessionLocal() as db, patch.object(checkpoint, "MEMORY_CACHE_FLUSH_BATCH", 2):
            handle.ensure(db, include_tree=False)
            while not handle.flush():
                pass
            ref = checkpoint.resolve_workspace_ref_for_flush(1129, tenant_key="test-tenant")
            for index in range(6):
                handle.write(db, f"/workspace/files/f{index}.md", f"new {index}")
            handle.write(db, "/workspace/notes/n.md", "created")  # a new directory and file: temporary ids
            expected = {f"/workspace/files/f{index}.md": f"new {index}" for index in range(6)}
            expected["/workspace/notes/n.md"] = "created"
            # More dirty nodes than one batch: each cycle saves some and leaves the rest
            # dirty. The mirror in Redis used to be rewritten from the still-dirty nodes
            # only, so the files just saved went back to their old content there, and new
            # files kept their temporary id while the directory index named the real one.
            cycles = 0
            while store.peek_workspace(1129, tenant_key="test-tenant").dirty:
                self.assertTrue(checkpoint.run_checkpoint_cycle(ref)[0])
                cycles += 1
                self.assertLess(cycles, 20)
                stored = store.load_workspace_mirror(ref)
                self.assertEqual(
                    sorted(child for children in stored.children_by_parent.values() for child in children),
                    sorted(stored.nodes),
                )
                for path, content in expected.items():
                    self.assertEqual(handle.read_file(db, path), content, f"{path} after cycle {cycles}")
            self.assertGreater(cycles, 1)
            handle.append(db, "/workspace/notes/n.md", "!")
            self.assertEqual(handle.read_file(db, "/workspace/notes/n.md"), "created!")
            handle.close(db)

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
                # Even an initial read records guidance in the metadata.
                with self.assertRaises(WorkspaceLockLostError):
                    handle.bash(db, "cat files/demo.txt")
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
        enforce_foreign_keys(engine)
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
        # Longer than one SQLite busy timeout (5 s): a slow disk can keep the log writer waiting.
        deadline = time.time() + 20.0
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

            self.assertEqual(self._files(first_db, 11), {"demo.txt": "first", "first.txt": "one\n"})
            self.assertEqual(self._files(second_db, 22), {"demo.txt": "second", "second.txt": "two\n"})
            self.assertEqual(self._files(first_db, 22), {})
            self.assertEqual(self._files(second_db, 11), {})

            self.assertEqual(self._wait_for_commands(first_db, 1), ["echo one > /workspace/files/first.txt"])
            self.assertEqual(self._wait_for_commands(second_db, 1), ["echo two > /workspace/files/second.txt"])
            first.close(first_db)
            second.close(second_db)


class SetupIsCommittedTest(unittest.TestCase):
    """A mirror is published only after its rows are committed on a connection of our own."""

    def setUp(self) -> None:
        _persistent_harness.WorkspaceRefreshTest.setUp(self)

    def tearDown(self) -> None:
        _persistent_harness.WorkspaceRefreshTest.tearDown(self)

    def _workspace(self, db, workspace_id: int):
        from iruka_vfs.service_ops.state import get_workspace_state_store

        row = VFSWorkspace(
            id=workspace_id, tenant_id="test-tenant", runtime_key=f"runtime:setup-{workspace_id}", metadata_json={}
        )
        db.add(row)
        db.commit()
        handle = _handle(workspace_id, {"/workspace/files/demo.txt": "hello", "/workspace/docs/a.md": "a"}, row=row)
        return handle, row, get_workspace_state_store()

    def _rows(self, db, workspace_id: int):
        db.rollback()
        rows = list(db.scalars(select(VFSFileNode).where(VFSFileNode.workspace_id == workspace_id)))
        files = {row.name: row.content_text for row in rows if row.node_type == "file"}
        return files, [row for row in rows if row.parent_id is None]

    def test_setup_outlives_a_rollback_of_the_request(self) -> None:
        stack = without_background_checkpoints(self.SessionLocal)
        self.addCleanup(stack.close)
        with self.SessionLocal() as db:
            handle, _row, _store = self._workspace(db, 31)
            handle.ensure(db, include_tree=False)
            db.rollback()  # the request fails after setting the workspace up
            files, roots = self._rows(db, 31)
            self.assertEqual(files, {"demo.txt": "hello", "a.md": "a"})
            self.assertEqual(len(roots), 1)
            handle.write(db, "/workspace/files/demo.txt", "changed")
            self.assertTrue(handle.flush())
            self.assertEqual(self._rows(db, 31)[0]["demo.txt"], "changed")

    def test_setup_does_not_touch_the_request_session(self) -> None:
        with self.SessionLocal() as db:
            handle, row, _store = self._workspace(db, 32)
            handle.ensure(db, include_tree=False)
            # The row object knows the metadata, and the session has nothing to write for it:
            # a pending UPDATE here would become a row lock in the request's transaction.
            self.assertTrue(row.metadata_json["virtual_workspace_ready"])
            self.assertEqual((list(db.new), list(db.dirty)), ([], []))

    def test_a_crash_between_commit_and_publish_leaves_rows_the_next_ensure_builds_on(self) -> None:
        from iruka_vfs.service_ops import bootstrap
        from iruka_vfs.sqlalchemy_models import VFSShellSession

        with self.SessionLocal() as db:
            handle, _row, store = self._workspace(db, 33)
            with patch.object(bootstrap, "set_workspace_mirror", side_effect=RuntimeError("process killed")):
                with self.assertRaisesRegex(RuntimeError, "process killed"):
                    handle.ensure(db, include_tree=False)
            self.assertIsNone(store.peek_workspace(33, tenant_key="test-tenant"))
            self.assertEqual(len(self._rows(db, 33)[1]), 1)  # committed before the publish was tried

            handle.ensure(db, include_tree=False)
            files, roots = self._rows(db, 33)
            self.assertEqual((files, len(roots)), ({"demo.txt": "hello", "a.md": "a"}, 1))
            sessions = list(db.scalars(select(VFSShellSession).where(VFSShellSession.workspace_id == 33)))
            self.assertEqual(len(sessions), 1)
            self.assertEqual(store.peek_workspace(33, tenant_key="test-tenant").session_id, sessions[0].id)

    def test_a_failed_setup_leaves_nothing_behind(self) -> None:
        from iruka_vfs.service_ops import bootstrap

        with self.SessionLocal() as db:
            handle, _row, store = self._workspace(db, 34)
            with patch.object(bootstrap, "get_or_create_session", side_effect=RuntimeError("no session")):
                with self.assertRaisesRegex(RuntimeError, "no session"):
                    handle.ensure(db, include_tree=False)
            self.assertIsNone(store.peek_workspace(34, tenant_key="test-tenant"))
            self.assertEqual(self._rows(db, 34), ({}, []))

    def test_a_mirror_whose_rows_were_deleted_is_not_reported_as_saved(self) -> None:
        from sqlalchemy import delete

        from iruka_vfs.sqlalchemy_models import VFSShellSession

        stack = without_background_checkpoints(self.SessionLocal)
        self.addCleanup(stack.close)
        with self.SessionLocal() as db:
            handle, _row, store = self._workspace(db, 35)
            handle.ensure(db, include_tree=False)
            handle.write(db, "/workspace/files/demo.txt", "changed")
            db.execute(delete(VFSShellCommand))
            db.execute(delete(VFSShellSession).where(VFSShellSession.workspace_id == 35))
            db.execute(delete(VFSFileNode).where(VFSFileNode.workspace_id == 35, VFSFileNode.node_type == "file"))
            db.execute(delete(VFSFileNode).where(VFSFileNode.workspace_id == 35, VFSFileNode.name != ""))
            db.execute(delete(VFSFileNode).where(VFSFileNode.workspace_id == 35))
            db.commit()

            with self.assertLogs("iruka_vfs.mirror.checkpoint", level="ERROR") as logs:
                self.assertFalse(handle.flush())
            self.assertIn("neither its shell session nor its root directory", logs.output[0])
            peek = store.peek_workspace(35, tenant_key="test-tenant")
            self.assertTrue(peek.dirty)
            self.assertEqual(store.get_error_payload(peek.ref)["error_type"], "WorkspaceRowsMissing")
            self.assertEqual(self._rows(db, 35), ({}, []))  # and nothing half-written


class DeletesReachTheDatabaseTest(unittest.TestCase):
    """rm, rmdir, find -delete and mv with the database repositories: rows go, through the checkpoint."""

    def setUp(self) -> None:
        import importlib

        _persistent_harness.WorkspaceRefreshTest.setUp(self)
        stack = without_background_checkpoints(self.SessionLocal)
        self.addCleanup(stack.close)
        # The engine has one connection (StaticPool), which SQLite does not let two threads
        # use at once: keep the command-log thread off it.
        shell = importlib.import_module("iruka_vfs.integrations.agent.shell")
        stack.enter_context(patch.object(shell, "enqueue_virtual_command_log", lambda *args, **kwargs: None))

    def tearDown(self) -> None:
        _persistent_harness.WorkspaceRefreshTest.tearDown(self)

    def _workspace(self, db, workspace_id: int, files: dict[str, str]):
        row = VFSWorkspace(
            id=workspace_id, tenant_id="test-tenant", runtime_key=f"runtime:hardening-{workspace_id}", metadata_json={}
        )
        db.add(row)
        db.commit()
        handle = _handle(workspace_id, files, row=row)
        handle.ensure(db, include_tree=False)
        return handle

    def _ok(self, handle, db, command: str) -> None:
        result = handle.bash(db, command)
        self.assertEqual((result["exit_code"], result["stderr"]), (0, ""), command)
        # Nothing of it is pending on the request session.
        self.assertEqual((list(db.new), list(db.dirty), list(db.deleted)), ([], [], []), command)

    def _stored(self, workspace_id: int) -> dict[str, str | None]:
        """Path -> content (None for a directory) as the database has it."""
        with self.SessionLocal() as other:
            rows = {row.id: row for row in other.scalars(select(VFSFileNode).where(VFSFileNode.workspace_id == workspace_id))}

            def path(row) -> str:
                return "" if row.parent_id is None else f"{path(rows[row.parent_id])}/{row.name}"

            return {path(row): (row.content_text if row.node_type == "file" else None) for row in rows.values()}

    def test_reopening_with_new_seed_files_checks_growth_before_writing(self) -> None:
        with self.SessionLocal() as db:
            first = self._workspace(db, 91, {"a": "1234", "deleted": "old"})
            self._ok(first, db, "rm deleted")
            first.close(db)
            original = self._stored(91)
            seed = {"a": "ignored", "deleted": "ignored", "d/b": "汉", "d/c": "x"}
            for method in ("ensure", "bootstrap_snapshot"):
                for setting, limit in (("VFS_MAX_WORKSPACE_BYTES", 7), ("VFS_MAX_WORKSPACE_NODES", 5)):
                    with self.subTest(method=method, setting=setting), patch.object(constants, setting, limit):
                        reopened = _handle(91, seed, row=first.workspace)
                        with self.assertRaisesRegex(WorkspaceLimitError, setting):
                            getattr(reopened, method)(db, include_tree=False)
                        self.assertEqual(self._stored(91), original)
                aliases = _handle(91, {"b": "one", "/workspace/b": "two"}, row=first.workspace)
                with self.assertRaisesRegex(ValueError, "duplicate workspace seed path"):
                    getattr(aliases, method)(db, include_tree=False)
                self.assertEqual(self._stored(91), original)
            # Directories count once, and only retained contents consume bytes.
            with patch.object(constants, "VFS_MAX_WORKSPACE_BYTES", 8), patch.object(
                constants, "VFS_MAX_WORKSPACE_NODES", 6
            ):
                final = _handle(91, seed, row=first.workspace)
                final.ensure(db, include_tree=False)
                self.assertEqual(final.read_directory(db, "."), {
                    "/workspace/a": "1234", "/workspace/d/b": "汉", "/workspace/d/c": "x",
                })
                final.close(db)

    def test_existing_files_are_not_charged_for_ignored_seed_content(self) -> None:
        with self.SessionLocal() as db:
            first = self._workspace(db, 92, {})
            first.write(db, "mine", "kept")
            first.close(db)
            with patch.object(constants, "VFS_MAX_WORKSPACE_BYTES", 1), patch.object(
                constants, "VFS_MAX_FILE_BYTES", 1
            ), patch.object(constants, "VFS_MAX_WORKSPACE_NODES", 1):
                reopened = _handle(92, {"mine": "does not replace the file"}, row=first.workspace)
                self.assertEqual(reopened.read_file(db, "mine"), "kept")
                reopened.close(db)

    def test_path_reuse_and_swaps_are_saved_even_across_batch_boundaries(self) -> None:
        from iruka_vfs.mirror import checkpoint

        cases = [
            ("rm a && echo new > a", {"a": "new\n", "b": "B"}),
            ("mv a c && echo new > a", {"a": "new\n", "b": "B", "c": "A"}),
            ("mv a c && mv b a && mv c b", {"a": "B", "b": "A"}),
            ("rm a && mv b a", {"a": "B"}),
            ("rm a && mkdir a && mv b a/b", {"a": None, "a/b": "B"}),
        ]
        with self.SessionLocal() as db, patch.object(checkpoint, "MEMORY_CACHE_FLUSH_BATCH", 1):
            for workspace_id, (command, expected) in enumerate(cases, 81):
                with self.subTest(command=command):
                    handle = self._workspace(db, workspace_id, {"a": "A", "b": "B"})
                    self._ok(handle, db, command)
                    self.assertTrue(handle.flush())
                    stored = {"": None, "/workspace": None}
                    stored.update({f"/workspace/{key}": value for key, value in expected.items()})
                    self.assertEqual(self._stored(workspace_id), stored)

    def test_directory_moves_leave_a_reachable_tree_after_each_batch(self) -> None:
        from iruka_vfs.mirror import checkpoint

        with self.SessionLocal() as db, patch.object(checkpoint, "MEMORY_CACHE_FLUSH_BATCH", 1):
            handle = self._workspace(db, 91, {"x/y/dir/a": "hello"})
            self._ok(handle, db, "mv x/y y && mv x y/dir/x")
            ref = checkpoint.resolve_workspace_ref_for_flush(91, tenant_key="test-tenant")
            self.assertEqual(checkpoint.run_checkpoint_cycle(ref), (True, True))
            stored = self._stored(91)
            self.assertIn("/workspace/x", stored)
            self.assertEqual(stored["/workspace/y/dir/a"], "hello")
            self.assertTrue(handle.flush())
            self.assertIn("/workspace/y/dir/x", self._stored(91))

    def test_multi_statement_deletes_follow_the_stored_parent_links(self) -> None:
        with self.SessionLocal() as db:
            handle = self._workspace(db, 92, {f"x/y/a{i}": "hello" for i in range(501)})
            self._ok(handle, db, "mv x/y y && rm -r x && rm -r y && mkdir x && echo hi > x/new")
            self.assertTrue(handle.flush())
            self.assertEqual(self._stored(92), {"": None, "/workspace": None, "/workspace/x": None,
                                                "/workspace/x/new": "hi\n"})

    def test_reused_row_id_in_another_workspace_is_not_overwritten(self) -> None:
        from sqlalchemy import delete

        with self.SessionLocal() as db:
            handle = self._workspace(db, 93, {"a": "hello"})
            handle.write(db, "a", "pending")
            db.execute(delete(VFSFileNode).where(VFSFileNode.name == "a"))
            db.commit()
            self._workspace(db, 94, {"b": "world"})
            original = self._stored(94)
            self.assertFalse(handle.flush())
            self.assertEqual(self._stored(94), original)
            self.assertEqual(handle.read_file(db, "a"), "pending")

    def test_staged_names_roll_back_when_writing_the_final_paths_fails(self) -> None:
        from iruka_vfs.dependency_resolution import resolve_vfs_repositories

        with self.SessionLocal() as db:
            handle = self._workspace(db, 80, {"a": "A", "b": "B"})
            original = self._stored(80)
            self._ok(handle, db, "mv a c && mv b a && mv c b")
            repository = resolve_vfs_repositories().node
            with patch.object(type(repository), "update_node_content", side_effect=RuntimeError("offline")):
                self.assertFalse(handle.flush())
            self.assertEqual(self._stored(80), original)
            self.assertTrue(handle.flush())
            self.assertEqual(self._stored(80), {**original, "/workspace/a": "B", "/workspace/b": "A"})

    def test_removed_and_renamed_seed_files_stay_gone_on_reopen(self) -> None:
        files = {"old": "A", "docs/remove": "B"}
        with self.SessionLocal() as db:
            handle = self._workspace(db, 89, files)
            self._ok(handle, db, "mv old moved && rm -r docs")
            handle.close(db)
            expected = {"/workspace/moved": "A"}
            for seed in ({}, files, {**files, "added": "C"}):
                with self.subTest(seed=seed):
                    reopened = _handle(89, seed, row=handle.workspace)
                    reopened.bootstrap_snapshot(db, include_tree=False)
                    if "added" in seed:
                        expected["/workspace/added"] = "C"
                    self.assertEqual(reopened.read_directory(db, "."), expected)
                    self.assertNotIn("/workspace/docs", self._stored(89))
                    reopened.close(db)

    def test_existing_node_update_does_not_succeed_when_the_row_has_disappeared(self) -> None:
        from sqlalchemy import delete

        with self.SessionLocal() as db:
            handle = self._workspace(db, 90, {"a": "old", "b": "kept"})
            handle.edit(db, "a", "old", "pending")
            db.execute(delete(VFSFileNode).where(VFSFileNode.name == "a"))
            db.commit()
            self.assertFalse(handle.flush())
            self.assertEqual(handle.read_file(db, "a"), "pending")
            self.assertEqual(self._stored(90)["/workspace/b"], "kept")

    def test_changed_file_missing_from_repository_stays_dirty(self) -> None:
        from sqlalchemy import delete

        with self.SessionLocal() as db:
            handle = self._workspace(db, 86, {"a": "old"})
            handle.write(db, "a", "unsaved")
            handle.write(db, "b", "also pending")
            db.execute(delete(VFSFileNode).where(VFSFileNode.name == "a"))
            db.commit()
            self.assertFalse(handle.flush())
            self.assertEqual(self._stored(86), {"": None, "/workspace": None})
            self.assertEqual(handle.read_file(db, "a"), "unsaved")
            with self.assertRaisesRegex(RuntimeError, "could not flush"):
                handle.close(db)
            self.assertFalse(handle.closed)

    def test_close_drains_batches_and_a_bounded_flush_cannot_report_early_success(self) -> None:
        from iruka_vfs.mirror import checkpoint
        from iruka_vfs.service_ops import file_api

        with self.SessionLocal() as db, patch.object(checkpoint, "MEMORY_CACHE_FLUSH_BATCH", 2):
            handle = self._workspace(db, 87, {})
            expected = {f"/workspace/f{i}": str(i) for i in range(7)}
            for path, value in expected.items():
                handle.write(db, path, value)
            with patch.object(file_api, "_MAX_FLUSH_PASSES", 1):
                self.assertFalse(handle.flush())
                with self.assertRaisesRegex(RuntimeError, "could not flush"):
                    handle.close(db)
            self.assertFalse(handle.closed)
            self.assertTrue(handle.close(db)["released"])
            reopened = _handle(87, {}, row=handle.workspace)
            self.assertEqual(reopened.read_directory(db, "."), expected)

    def test_close_does_not_discard_a_write_arriving_after_flush(self) -> None:
        from iruka_vfs.mirror import checkpoint

        with self.SessionLocal() as db:
            handle = self._workspace(db, 88, {"a": "old"})
            handle.write(db, "a", "before")
            real_cycle = checkpoint.run_checkpoint_cycle

            def write_after_save(ref):
                outcome = real_cycle(ref)
                handle.append(db, "a", "+after")
                return outcome

            with patch.object(checkpoint, "run_checkpoint_cycle", side_effect=write_after_save):
                with self.assertRaisesRegex(RuntimeError, "close"):
                    handle.close(db)
            self.assertFalse(handle.closed)
            self.assertEqual(handle.read_file(db, "a"), "before+after")
            self.assertTrue(handle.close(db)["released"])
            self.assertEqual(self._stored(88)["/workspace/a"], "before+after")

    def test_removed_files_and_directories_leave_the_database(self) -> None:
        files = {"/workspace/files/demo.txt": "hello", "/workspace/docs/a.md": "a", "/workspace/docs/deep/b.md": "b"}
        with self.SessionLocal() as db:
            handle = self._workspace(db, 51, files)
            self._ok(handle, db, "rm /workspace/files/demo.txt")
            self._ok(handle, db, "rmdir /workspace/files")
            self._ok(handle, db, "rm -r /workspace/docs")
            self.assertTrue(handle.flush())
            self.assertEqual(self._stored(51), {"": None, "/workspace": None})
            self.assertFalse(self.service_state.get_workspace_state_store().peek_workspace(51, tenant_key="test-tenant").dirty)
            # A mirror built from the database again agrees.
            handle.refresh(db, include_tree=False)
            self.assertEqual(handle.bash(db, "find /workspace")["stdout"], "/workspace")

    def test_a_removal_is_not_undone_by_a_rollback_of_the_request(self) -> None:
        with self.SessionLocal() as db:
            handle = self._workspace(db, 52, {"/workspace/files/demo.txt": "hello", "/workspace/files/keep.txt": "k"})
            self._ok(handle, db, "rm /workspace/files/demo.txt")
            db.rollback()
            self.assertTrue(handle.flush())
            self.assertEqual(sorted(self._stored(52)), ["", "/workspace", "/workspace/files", "/workspace/files/keep.txt"])

    def test_find_delete_and_mv_onto_an_existing_file(self) -> None:
        files = {"/workspace/a.log": "1", "/workspace/b.log": "2", "/workspace/new.txt": "new", "/workspace/old.txt": "old"}
        with self.SessionLocal() as db:
            handle = self._workspace(db, 53, files)
            self._ok(handle, db, "find /workspace -name '*.log' -delete")
            self._ok(handle, db, "mv /workspace/new.txt /workspace/old.txt")
            self.assertTrue(handle.flush())
            self.assertEqual(self._stored(53), {"": None, "/workspace": None, "/workspace/old.txt": "new"})

    def test_a_file_moved_out_of_a_directory_survives_its_removal(self) -> None:
        with self.SessionLocal() as db:
            handle = self._workspace(db, 54, {"/workspace/tmp/keep.txt": "keep", "/workspace/tmp/drop.txt": "drop"})
            self._ok(handle, db, "mv /workspace/tmp/keep.txt /workspace/keep.txt && rm -r /workspace/tmp")
            self.assertTrue(handle.flush())
            self.assertEqual(self._stored(54), {"": None, "/workspace": None, "/workspace/keep.txt": "keep"})

    def test_removing_the_directory_the_saved_session_is_in(self) -> None:
        from iruka_vfs.sqlalchemy_models import VFSShellSession

        with self.SessionLocal() as db:
            handle = self._workspace(db, 55, {"/workspace/tmp/a.txt": "a"})
            self._ok(handle, db, "cd /workspace/tmp")
            self.assertTrue(handle.flush())  # the session row now names /workspace/tmp
            # Another agent removes it (the one inside is refused), so nobody changed directory.
            removed = handle.bash(db, "rm -r /workspace/tmp", agent="other")
            self.assertEqual((removed["exit_code"], removed["stderr"]), (0, ""))
            self.assertEqual(handle.bash(db, "pwd")["stdout"], "/workspace")
            self.assertTrue(handle.flush())
            self.assertEqual(self._stored(55), {"": None, "/workspace": None})
            self.assertFalse(self.service_state.get_workspace_state_store().peek_workspace(55, tenant_key="test-tenant").dirty)
        with self.SessionLocal() as other:
            session = other.scalars(select(VFSShellSession).where(VFSShellSession.workspace_id == 55)).one()
            home = other.scalars(
                select(VFSFileNode.id).where(VFSFileNode.workspace_id == 55, VFSFileNode.name == "workspace")
            ).one()
            self.assertEqual(session.cwd_node_id, home)

    def test_a_new_directory_the_session_moved_into_is_saved_with_it(self) -> None:
        from iruka_vfs.sqlalchemy_models import VFSShellSession

        with self.SessionLocal() as db:
            handle = self._workspace(db, 56, {"/workspace/a.txt": "a"})
            self._ok(handle, db, "mkdir /workspace/fresh && cd /workspace/fresh && echo x > here.txt")
            self.assertTrue(handle.flush())
            self.assertEqual(self._stored(56)["/workspace/fresh/here.txt"], "x\n")
        with self.SessionLocal() as other:
            session = other.scalars(select(VFSShellSession).where(VFSShellSession.workspace_id == 56)).one()
            fresh = other.scalars(select(VFSFileNode.id).where(VFSFileNode.workspace_id == 56, VFSFileNode.name == "fresh")).one()
            self.assertEqual(session.cwd_node_id, fresh)

    def test_a_removal_waits_for_a_pass_that_writes_every_change(self) -> None:
        many = int(constants.MEMORY_CACHE_FLUSH_BATCH) + 20
        files = {f"/workspace/box/f{index:03}.txt": "old" for index in range(many)}
        with self.SessionLocal() as db:
            handle = self._workspace(db, 57, files)
            # Every file leaves the directory, more of them than one pass writes, then it goes.
            self._ok(handle, db, "mkdir /workspace/out && mv /workspace/box/*.txt /workspace/out/ && rmdir /workspace/box")
            self.assertTrue(handle.flush())
            stored = self._stored(57)
            self.assertNotIn("/workspace/box", stored)
            self.assertEqual(len([path for path in stored if path.startswith("/workspace/out/")]), many)

    def test_a_file_made_and_removed_before_a_save_never_reaches_the_database(self) -> None:
        with self.SessionLocal() as db:
            handle = self._workspace(db, 58, {"/workspace/a.txt": "a"})
            self._ok(handle, db, "echo x > /workspace/t.txt && rm /workspace/t.txt")
            mirror = self.service_state.get_workspace_state_store().get_workspace_mirror(58, tenant_key="test-tenant")
            self.assertEqual(mirror.deleted_node_ids, [])
            self.assertTrue(handle.flush())
            self.assertEqual(self._stored(58), {"": None, "/workspace": None, "/workspace/a.txt": "a"})


class UncommittedWorkspaceRowTest(unittest.TestCase):
    """Two real connections (a SQLite file): the setup connection cannot see an uncommitted row."""

    def setUp(self) -> None:
        _persistent_harness.WorkspaceRefreshTest.setUp(self)
        self.engine.dispose()
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.engine = create_engine(f"sqlite+pysqlite:///{self._directory.name}/vfs.db", future=True)
        enforce_foreign_keys(self.engine)
        Base.metadata.create_all(bind=self.engine)
        self.SessionLocal = sessionmaker(bind=self.engine, autoflush=False, autocommit=False, class_=Session)

    def tearDown(self) -> None:
        _persistent_harness.WorkspaceRefreshTest.tearDown(self)

    def test_cold_setup_does_not_discard_or_commit_pending_host_metadata(self) -> None:
        self.enterContext(without_background_checkpoints(self.SessionLocal))
        with self.SessionLocal(autoflush=True) as db:
            row = VFSWorkspace(id=43, tenant_id="test-tenant", runtime_key="runtime:hardening-43",
                               metadata_json={"host": "original"})
            db.add(row)
            db.commit()
            db.refresh(row)
            handle = _handle(43, row=row)
            row.metadata_json = {"host": "pending"}
            for setup in (handle.ensure, handle.bootstrap_snapshot):
                with self.assertRaisesRegex(iruka_vfs.WorkspaceNotCommittedError, "commit or roll back"):
                    setup(db, include_tree=False)
                self.assertIn(row, db.dirty)
                self.assertEqual(row.metadata_json, {"host": "pending"})
                with self.SessionLocal() as other:
                    self.assertEqual(other.get(VFSWorkspace, 43).metadata_json, {"host": "original"})
                    self.assertIsNone(other.scalar(select(VFSFileNode)))
            db.commit()
            handle.ensure(db, include_tree=False)
            self.assertEqual(row.metadata_json["host"], "pending")
            handle.close(db)

    def test_ensure_refuses_a_workspace_row_that_is_not_committed(self) -> None:
        from iruka_vfs.service_ops.state import get_workspace_state_store

        stack = without_background_checkpoints(self.SessionLocal)
        self.addCleanup(stack.close)
        with self.SessionLocal() as db:
            row = VFSWorkspace(id=41, tenant_id="test-tenant", runtime_key="runtime:uncommitted-41", metadata_json={})
            db.add(row)
            db.flush()
            handle = _handle(41, row=row)
            for setup in (handle.ensure, handle.bootstrap_snapshot):
                with self.assertRaisesRegex(iruka_vfs.WorkspaceNotCommittedError, "commit the transaction"):
                    setup(db, include_tree=False)
            self.assertIsNone(get_workspace_state_store().peek_workspace(41, tenant_key="test-tenant"))

            db.commit()
            handle.ensure(db, include_tree=False)
            db.rollback()
            self.assertEqual(handle.read_file(db, "/workspace/files/demo.txt"), "hello")
            handle.write(db, "/workspace/files/demo.txt", "changed")
            self.assertTrue(handle.flush())
        with self.SessionLocal() as other:
            names = {row.name: row.content_text for row in other.scalars(select(VFSFileNode))}
            self.assertEqual(names["demo.txt"], "changed")


    def test_callers_that_set_one_workspace_up_at_once_do_it_once(self) -> None:
        import threading

        from iruka_vfs.sqlalchemy_models import VFSShellSession

        stack = without_background_checkpoints(self.SessionLocal)
        self.addCleanup(stack.close)
        with self.SessionLocal() as db:
            db.add(VFSWorkspace(id=42, tenant_id="test-tenant", runtime_key="runtime:hardening-42", metadata_json={}))
            db.commit()
        failures: list[BaseException] = []
        start = threading.Barrier(4)

        def caller() -> None:
            try:
                with self.SessionLocal() as db:
                    handle = _handle(42, row=db.get(VFSWorkspace, 42))
                    db.rollback()  # no transaction of this request is open while it waits
                    start.wait(5)
                    handle.ensure(db, include_tree=False)
            except BaseException as exc:  # noqa: BLE001 - reported below
                failures.append(exc)

        threads = [threading.Thread(target=caller) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(failures, [])
        with self.SessionLocal() as db:
            nodes = list(db.scalars(select(VFSFileNode).where(VFSFileNode.workspace_id == 42)))
            self.assertEqual(sorted(node.name for node in nodes), ["", "demo.txt", "files", "workspace"])
            self.assertEqual(len(list(db.scalars(select(VFSShellSession).where(VFSShellSession.workspace_id == 42)))), 1)


class TreeCycleTest(_converged.ConvergedApiTestBase):
    def test_a_parent_loop_raises_instead_of_spinning(self) -> None:
        from types import SimpleNamespace

        from iruka_vfs.mirror.indexing import WorkspaceTreeCorruptError, mirror_node_path_locked

        first = SimpleNamespace(id=1, parent_id=2, name="a")
        second = SimpleNamespace(id=2, parent_id=1, name="b")
        mirror = SimpleNamespace(workspace_id=7, nodes={1: first, 2: second})
        with self.assertRaisesRegex(WorkspaceTreeCorruptError, "workspace 7 .* node 1 is its own ancestor"):
            mirror_node_path_locked(mirror, first)
        own_parent = SimpleNamespace(id=3, parent_id=3, name="c")
        with self.assertRaises(WorkspaceTreeCorruptError):
            mirror_node_path_locked(SimpleNamespace(workspace_id=7, nodes={3: own_parent}), own_parent)

    def test_a_node_cannot_be_moved_below_itself(self) -> None:
        from iruka_vfs import service
        from iruka_vfs.runtime import filesystem

        handle = self._handle(1411, {"/workspace/a/b/f.txt": "x"})
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)

            def attempt(mirror):
                by_name = {node.name: node for node in mirror.nodes.values()}
                revision = mirror.revision
                with self.assertRaisesRegex(ValueError, "cannot move /workspace/a into itself"):
                    filesystem._mutate_move_node(mirror, by_name["a"], parent_id=int(by_name["b"].id), name="a")
                with self.assertRaisesRegex(ValueError, "into itself"):
                    filesystem._mutate_move_node(mirror, by_name["a"], parent_id=int(by_name["a"].id), name="a")
                self.assertEqual(mirror.revision, revision)
                return None, False

            service._mutate_workspace_mirror(1411, tenant_key="test-tenant", mutate=attempt)
            self.assertEqual(handle.read_file(db, "/workspace/a/b/f.txt"), "x")


class CommandLogWorkerTest(_converged.ConvergedApiTestBase):
    def test_reconfiguring_retires_the_previous_log_worker(self) -> None:
        import threading

        def log_workers() -> list[threading.Thread]:
            return [thread for thread in threading.enumerate() if thread.name == "vfs-command-log-worker"]

        first = self._handle(1421, {"/workspace/files/demo.txt": "one"})
        with self.SessionLocal() as db:
            first.run(db, "cat /workspace/files/demo.txt")
            first.flush()
        before = log_workers()  # this configuration's worker, and maybe one still winding down
        self.assertTrue(before)

        _converged.ConvergedApiTestBase.setUp(self)  # configure_vfs_dependencies again
        second = self._handle(1422, {"/workspace/files/demo.txt": "one"})
        with self.SessionLocal() as db:
            second.run(db, "cat /workspace/files/demo.txt")
            second.flush()
        for thread in before:
            thread.join(5)
        self.assertFalse(
            [thread for thread in before if thread.is_alive()],
            "the worker of the previous configuration kept running",
        )
        self.assertEqual(len(log_workers()), 1)


class _RecordingLogs:
    def __init__(self) -> None:
        self.written: list = []
        self.command_log = self

    def bulk_insert_command_logs(self, db, payloads) -> None:
        self.written.extend(payloads)


class _NoSession:
    def rollback(self) -> None:
        pass

    def close(self) -> None:
        pass


class CommandLogFailureTest(unittest.TestCase):
    """A batch of command logs that cannot be written is dropped; the worker goes on."""

    def _start_worker(self, repositories):
        import queue
        import threading

        from iruka_vfs import runtime_state
        from iruka_vfs.service_ops import state

        log_queue: queue.Queue = queue.Queue()
        poll = patch.object(state, "_LOG_WORKER_POLL_SECONDS", 0.02)
        poll.start()
        self.addCleanup(poll.stop)
        # A queue that is not the module's own marks the worker as retired, which makes it
        # stop; stand in as the current queue for the length of the test.
        current = patch.object(state, "_log_queue", log_queue)
        current.start()
        worker = threading.Thread(
            target=state._virtual_command_log_worker,
            args=(repositories, runtime_state.worker_generation, log_queue, _NoSession),
            daemon=True,
        )
        worker.start()

        def stop() -> None:
            current.stop()
            worker.join(5)
            self.assertFalse(worker.is_alive())

        self.addCleanup(stop)
        return log_queue

    def _wait_for(self, condition, seconds: float = 5.0) -> bool:
        deadline = time.time() + seconds
        while time.time() < deadline:
            if condition():
                return True
            time.sleep(0.01)
        return condition()

    def test_a_failed_batch_is_dropped_and_the_next_one_is_written(self) -> None:
        class Broken(_RecordingLogs):
            def bulk_insert_command_logs(self, db, payloads) -> None:
                self.written.append("tried")
                if len(self.written) == 1:
                    raise RuntimeError("disk full")

        repositories = Broken()
        with self.assertLogs("iruka_vfs.service_ops.state", level="WARNING") as logs:
            log_queue = self._start_worker(repositories)
            log_queue.put(("", {"session_id": 7, "raw_cmd": "x"}))
            self.assertTrue(self._wait_for(lambda: bool(logs.output)))
            time.sleep(0.1)
            self.assertEqual(repositories.written, ["tried"])
            log_queue.put(("", {"session_id": 7, "raw_cmd": "y"}))
            self.assertTrue(self._wait_for(lambda: len(repositories.written) == 2))
        self.assertIn("disk full", logs.output[0])

    def _file_database(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        # No busy timeout: a locked file fails at once, as it does after 5 s by default.
        engine = create_engine(f"sqlite+pysqlite:///{directory.name}/logs.db", connect_args={"timeout": 0})
        self.addCleanup(engine.dispose)
        with engine.begin() as connection:
            connection.exec_driver_sql("CREATE TABLE logs (raw_cmd TEXT)")
        return engine

    def _write_while_locked(self, engine, *, release_on_attempt: int | None) -> int:
        """Write one log while another connection holds the write lock; returns the attempts."""
        from types import SimpleNamespace

        from iruka_vfs.service_ops import state

        attempts: list[int] = []
        with engine.connect() as holder:
            holder.exec_driver_sql("BEGIN IMMEDIATE")

            def bulk_insert_command_logs(db, payloads) -> None:
                attempts.append(1)
                if len(attempts) == release_on_attempt:
                    holder.rollback()
                db.connection().exec_driver_sql("INSERT INTO logs VALUES (?)", (payloads[0]["raw_cmd"],))
                db.commit()

            repositories = SimpleNamespace(
                command_log=SimpleNamespace(bulk_insert_command_logs=bulk_insert_command_logs)
            )
            with patch.object(state, "_LOG_RETRY_DELAY_SECONDS", 0.0):
                state._write_command_logs(repositories, sessionmaker(bind=engine), [{"raw_cmd": "x"}])
        return len(attempts)

    @staticmethod
    def _stored(engine) -> list[str]:
        with engine.connect() as connection:
            return [row[0] for row in connection.exec_driver_sql("SELECT raw_cmd FROM logs")]

    def test_a_batch_that_meets_a_busy_sqlite_file_is_written_once_it_is_free(self) -> None:
        engine = self._file_database()
        with self.assertNoLogs("iruka_vfs.service_ops.state", level="WARNING"):
            self.assertEqual(self._write_while_locked(engine, release_on_attempt=2), 2)
        self.assertEqual(self._stored(engine), ["x"])

    def test_a_sqlite_file_that_stays_busy_costs_the_batch(self) -> None:
        engine = self._file_database()
        with self.assertLogs("iruka_vfs.service_ops.state", level="WARNING") as logs:
            self.assertEqual(self._write_while_locked(engine, release_on_attempt=None), 3)
        self.assertIn("database is locked", logs.output[0])
        self.assertEqual(self._stored(engine), [])


class CheckpointExitHookTest(unittest.TestCase):
    """At interpreter exit a checkpoint that is being written is allowed to finish."""

    def setUp(self) -> None:
        from iruka_vfs import runtime_state

        self.runtime_state = runtime_state
        # Left set, the flag would stop every checkpoint worker started by later tests.
        self.addCleanup(runtime_state.checkpoint_exiting.clear)

    def _hook_in_thread(self):
        import threading

        from iruka_vfs.mirror import checkpoint

        finished = threading.Event()

        def run() -> None:
            checkpoint._finish_checkpoint_work_at_exit()
            finished.set()

        threading.Thread(target=run, daemon=True).start()
        return finished

    def test_the_hook_waits_for_a_checkpoint_in_progress(self) -> None:
        import threading

        from iruka_vfs.mirror import checkpoint

        entered = threading.Event()
        release = threading.Event()

        def worker() -> None:
            with checkpoint._announced_work():
                entered.set()
                release.wait(5)

        threading.Thread(target=worker, daemon=True).start()
        self.assertTrue(entered.wait(5))
        with patch.object(constants, "VFS_CHECKPOINT_EXIT_WAIT_SECONDS", 5.0):
            finished = self._hook_in_thread()
            self.assertFalse(finished.wait(0.2), "the hook returned while a checkpoint was being written")
            self.assertTrue(self.runtime_state.checkpoint_exiting.is_set())
            release.set()
            self.assertTrue(finished.wait(5))

    def test_the_hook_gives_up_after_the_configured_wait(self) -> None:
        import threading

        from iruka_vfs.mirror import checkpoint

        entered = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def worker() -> None:
            with checkpoint._announced_work():
                entered.set()
                release.wait(5)

        threading.Thread(target=worker, daemon=True).start()
        self.assertTrue(entered.wait(5))
        with patch.object(constants, "VFS_CHECKPOINT_EXIT_WAIT_SECONDS", 0.1):
            started = time.time()
            self.assertTrue(self._hook_in_thread().wait(5))
        self.assertLess(time.time() - started, 2.0)

    def test_the_hook_returns_at_once_when_nothing_is_being_written(self) -> None:
        with patch.object(constants, "VFS_CHECKPOINT_EXIT_WAIT_SECONDS", 5.0):
            started = time.time()
            self.assertTrue(self._hook_in_thread().wait(5))
        self.assertLess(time.time() - started, 1.0)

    def test_the_hook_is_registered_once(self) -> None:
        from iruka_vfs.mirror import checkpoint

        with patch.object(self.runtime_state, "checkpoint_exit_hook_registered", False):
            with patch("atexit.register") as register:
                checkpoint._register_exit_hook()
                checkpoint._register_exit_hook()
        register.assert_called_once_with(checkpoint._finish_checkpoint_work_at_exit)


class ExitingWorkerTest(_converged.ConvergedApiTestBase):
    def test_a_worker_told_to_exit_hands_its_entry_back(self) -> None:
        from iruka_vfs import runtime_state
        from iruka_vfs.mirror import checkpoint

        stack = without_background_checkpoints(self.SessionLocal)
        self.addCleanup(stack.close)
        handle = self._handle(1431, {"/workspace/files/demo.txt": "one"})
        with self.SessionLocal() as db:
            handle.write(db, "/workspace/files/demo.txt", "two")
            store = checkpoint.get_workspace_state_store()
            popped: list = []
            requeued: list = []
            original_pop = store.pop_checkpoint

            def pop_then_exit(timeout_seconds=1):
                ref = original_pop(timeout_seconds=0)
                if ref:
                    popped.append(ref)
                    runtime_state.checkpoint_exiting.set()  # the interpreter starts to exit now
                return ref

            self.addCleanup(runtime_state.checkpoint_exiting.clear)
            with patch.object(store, "pop_checkpoint", pop_then_exit), patch.object(
                store, "requeue_checkpoint", requeued.append
            ), patch.object(checkpoint, "_process_checkpoint_entry") as process, patch.object(
                runtime_state, "workspace_checkpoint_session_maker", self.SessionLocal
            ):
                checkpoint.workspace_checkpoint_worker(runtime_state.worker_generation)
            runtime_state.checkpoint_exiting.clear()
            self.assertEqual(len(popped), 1)
            self.assertEqual(requeued, popped)
            process.assert_not_called()
            self.assertTrue(handle.flush())


class RedisReadReuseTest(unittest.TestCase):
    """While the workspace lock is held, the mirror is fetched from Redis once, not per lookup."""

    def setUp(self) -> None:
        _redis_harness.EphemeralRedisFlowTest.setUp(self)
        stack = without_background_checkpoints(self.SessionLocal)
        self.addCleanup(stack.close)

    def tearDown(self) -> None:
        _redis_harness.EphemeralRedisFlowTest.tearDown(self)

    def _handle(self, workspace_id: int, files: dict[str, str]):
        key = f"runtime:reuse-{workspace_id}"
        row = VFSWorkspace(id=workspace_id, tenant_id="test-tenant", runtime_key=key, metadata_json={})
        seed = build_workspace_seed(runtime_key=key, tenant_id="test-tenant", workspace_files=files)
        return create_workspace(workspace=row, tenant_id="test-tenant", workspace_seed=seed)

    def _count_mirror_reads(self):
        original = self.redis_client.mget
        reads: list[int] = []

        def counting(keys):
            reads.append(1)
            return original(keys)

        patcher = patch.object(self.redis_client, "mget", counting)
        patcher.start()
        self.addCleanup(patcher.stop)
        return reads

    def test_host_reads_use_one_snapshot_even_for_nested_directories(self) -> None:
        files = {f"/workspace/docs/f{index}.md": f"text {index}" for index in range(60)}
        handle = self._handle(1430, files)
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
            handle.write(db, "docs/sub/note", "unsaved")
            reads = self._count_mirror_reads()
            self.assertEqual(handle.read_file(db, "docs/sub/note"), "unsaved")
            self.assertEqual(len(reads), 1)
            reads.clear()
            self.assertEqual(handle.read_directory(db, "docs", recursive=False), files)
            self.assertEqual(len(reads), 1)
            reads.clear()
            files["/workspace/docs/sub/note"] = "unsaved"
            directory = handle.read_directory(db, "docs")
            self.assertEqual(directory, files)
            self.assertEqual(list(directory), sorted(files))
            self.assertEqual(len(reads), 1)
            handle.close(db)

    def test_a_command_reads_the_mirror_a_fixed_number_of_times(self) -> None:
        files = {f"/workspace/docs/f{index}.md": f"needle {index}\n" for index in range(30)}
        handle = self._handle(1431, files)
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
            with handle.agent_session(db, guidance="compact") as shell:
                reads = self._count_mirror_reads()
                self.assertEqual(shell.run("cat /workspace/docs/f1.md")["exit_code"], 0)
                per_cat = len(reads)
                reads.clear()
                result = shell.run("grep -l needle /workspace/docs")
                self.assertEqual(len(result["stdout"].split()), 30)
                per_grep = len(reads)
                reads.clear()
                self.assertEqual(shell.run("echo more >> /workspace/docs/f1.md")["exit_code"], 0)
                per_append = len(reads)
            # Before the lock holder reused its copy, a grep over 30 files read the whole
            # workspace from Redis more than 60 times.
            self.assertLessEqual(per_cat, 1)
            self.assertLessEqual(per_grep, 1)
            self.assertLessEqual(per_append, 1)
            self.assertEqual(handle.read_file(db, "/workspace/docs/f1.md"), "needle 1\nmore\n")
            handle.close(db)

    def _record_stores(self, store):
        """Each store of the mirror, as True when only the metadata key was written."""
        stores: list[bool] = []
        original = type(store)._store_mirror

        def recording(self_store, mirror, *, nodes_unchanged):
            stores.append(bool(nodes_unchanged))
            return original(self_store, mirror, nodes_unchanged=nodes_unchanged)

        patcher = patch.object(type(store), "_store_mirror", recording)
        patcher.start()
        self.addCleanup(patcher.stop)
        return stores

    def test_find_delete_publishes_a_single_tree(self) -> None:
        store = self.service_state.get_workspace_state_store()
        handle = self._handle(1439, {f"docs/sub/f{index}": str(index) for index in range(60)})
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
            stores = self._record_stores(store)
            result = handle.bash(db, "find docs -delete")
            self.assertEqual(result["exit_code"], 0, result["stderr"])
            self.assertEqual(stores.count(False), 1)
            self.assertTrue(handle.flush())
            self.assertEqual(handle.read_directory(db, "."), {})
            handle.close(db)

    def test_reading_commands_do_not_store_the_files_again(self) -> None:
        from iruka_vfs.service_ops.state import get_workspace_state_store

        store = get_workspace_state_store()
        handle = self._handle(1437, {f"/workspace/docs/f{index}.md": f"needle {index}\n" for index in range(10)})
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
            with handle.agent_session(db, guidance="compact") as shell:
                self.assertEqual(shell.run("echo more >> /workspace/docs/f1.md")["exit_code"], 0)
                self.assertEqual(shell.run("echo new > /workspace/docs/new.md")["exit_code"], 0)
                self.assertTrue(store.peek_workspace(1437, tenant_key="test-tenant").dirty)
                stores = self._record_stores(store)
                # With unsaved changes pending, each of these used to write every file back
                # to Redis although it changed none. What they may record (which paths were
                # read back, the working directory) goes to the metadata key alone.
                self.assertEqual(shell.run("cat /workspace/docs/f2.md")["exit_code"], 0)
                self.assertEqual(shell.run("grep -l needle /workspace/docs")["exit_code"], 0)
                self.assertEqual(shell.run("ls /workspace/docs")["exit_code"], 0)
                self.assertEqual(shell.run("cd /workspace/docs")["exit_code"], 0)
                self.assertNotIn(False, stores)
                self.assertIn(True, stores)  # the change of directory at least
                stores.clear()
                # The same read again has nothing new to record: no store at all.
                self.assertEqual(shell.run("cat /workspace/docs/f2.md")["exit_code"], 0)
                self.assertEqual(stores, [])
                # What the metadata-only stores left in Redis still fits the files.
                self.assertEqual(shell.run("cat f1.md")["stdout"], "needle 1\nmore\n")
                self.assertEqual(shell.run("cat new.md")["stdout"], "new\n")
                self.assertEqual(shell.run("echo again >> f2.md")["exit_code"], 0)
            self.assertEqual(handle.read_file(db, "/workspace/docs/f2.md"), "needle 2\nagain\n")
            self.assertEqual(handle.read_file(db, "/workspace/docs/new.md"), "new\n")
            self.assertFalse(store.peek_workspace(1437, tenant_key="test-tenant").dirty)
            handle.close(db)

    def test_a_read_on_a_saved_workspace_stores_nothing(self) -> None:
        from iruka_vfs.service_ops.state import get_workspace_state_store

        store = get_workspace_state_store()
        handle = self._handle(1439, {f"/workspace/docs/f{index}.md": "text\n" for index in range(10)})
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
            self.assertTrue(handle.flush())
            self.assertEqual(handle.run(db, "cat /workspace/docs/f1.md", guidance="compact")["exit_code"], 0)
            stores = self._record_stores(store)
            self.assertEqual(handle.run(db, "cat /workspace/docs/f1.md", guidance="compact")["stdout"], "text\n")
            # Nothing changed, so nothing is stored: no node, and no metadata either.
            self.assertEqual(stores, [])
            state = store.peek_workspace(1439, tenant_key="test-tenant")
            self.assertFalse(state.dirty)
            self.assertEqual(handle.read_file(db, "/workspace/docs/f3.md"), "text\n")
            handle.close(db)

    def test_a_process_that_has_not_seen_the_workspace_uses_the_live_mirror(self) -> None:
        from iruka_vfs.service_ops import state
        from iruka_vfs.service_ops.state import get_workspace_state_store

        store = get_workspace_state_store()
        handle = self._handle(1441, {"/workspace/docs/a.md": "saved\n"})
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
            self.assertTrue(handle.flush())
            self.assertEqual(handle.bash(db, "echo unsaved >> /workspace/docs/a.md")["exit_code"], 0)
            self.assertEqual(handle.bash(db, "echo new > /workspace/docs/b.md")["exit_code"], 0)
            # Another process (or this one after a restart) has no per-process record of the
            # workspace. Its first call used to rebuild the mirror from the repository and
            # store that, dropping the unsaved changes.
            with state._workspace_cache_lock:
                state._workspace_cache.clear()
            other = self._handle(1441, {"/workspace/docs/a.md": "saved\n"})
            stores = self._record_stores(store)
            snapshot = other.ensure(db, include_tree=False)
            self.assertEqual(stores, [])
            self.assertEqual(snapshot["workspace_id"], 1441)
            state_now = store.peek_workspace(1441, tenant_key="test-tenant")
            self.assertTrue(state_now.dirty)
            self.assertEqual(other.read_file(db, "/workspace/docs/a.md"), "saved\nunsaved\n")
            self.assertEqual(other.append(db, "/workspace/docs/b.md", "!")["created"], False)
            self.assertEqual(other.bash(db, "cat /workspace/docs/b.md")["stdout"], "new\n!")
            other.flush(db)
            other.close(db)

    def test_setup_waits_for_a_caller_that_is_already_setting_the_workspace_up(self) -> None:
        import threading

        from iruka_vfs.mirror.context import workspace_scope_for_db
        from iruka_vfs.mirror.mutation import mark_workspace_lock_held
        from iruka_vfs.service_ops.state import get_workspace_state_store

        store = get_workspace_state_store()
        files = {"/workspace/docs/a.md": "a\n"}
        first, second = self._handle(1451, files), self._handle(1451, files)
        outcome: dict[str, object] = {}

        def late_caller() -> None:
            try:
                with self.SessionLocal() as other_db:
                    outcome["snapshot"] = second.ensure(other_db, include_tree=False)
            except BaseException as exc:  # reported by the assertions below
                outcome["error"] = exc

        with self.SessionLocal() as db:
            ref = store.workspace_ref(workspace_id=1451, tenant_key="test-tenant", scope_key=workspace_scope_for_db(db))
            lock = store.workspace_lock(workspace_ref=ref)
            self.assertTrue(lock.acquire(blocking=True))
            thread = threading.Thread(target=late_caller, daemon=True)
            try:
                thread.start()
                thread.join(0.3)
                # It found no mirror, and waits instead of building a second one.
                self.assertTrue(thread.is_alive())
                self.assertIsNone(store.peek_workspace(1451, tenant_key="test-tenant"))
                stores = self._record_stores(store)
                with mark_workspace_lock_held(ref, lock):
                    snapshot = first.ensure(db, include_tree=False)
            finally:
                lock.release()
            thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertNotIn("error", outcome)
            self.assertEqual(stores, [False])  # the mirror was built and stored once
            self.assertEqual(outcome["snapshot"]["session_id"], snapshot["session_id"])
            first.close(db)

    def test_run_reads_the_mirror_a_few_times(self) -> None:
        from iruka_vfs.service_ops.state import get_workspace_state_store

        handle = self._handle(1433, {f"/workspace/docs/f{index}.md": "text\n" for index in range(30)})
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
            self.assertTrue(handle.flush())
            reads = self._count_mirror_reads()
            self.assertEqual(handle.run(db, "echo more >> /workspace/docs/f1.md")["exit_code"], 0)
            # The command, its outline, one save. "Is there anything to save" used to load the
            # whole workspace each time, and the outline loaded it once per file.
            self.assertLessEqual(len(reads), 5)
            reads.clear()
            self.assertEqual(handle.run(db, "cat /workspace/docs/f1.md", guidance="compact")["exit_code"], 0)
            self.assertLessEqual(len(reads), 4)
            # run saves what the command wrote, so nothing is left for the background worker.
            state = get_workspace_state_store().peek_workspace(1433, tenant_key="test-tenant")
            self.assertFalse(state.dirty)
            handle.close(db)

    def test_flushing_a_saved_workspace_does_not_load_it(self) -> None:
        from iruka_vfs.mirror import checkpoint

        handle = self._handle(1434, {"/workspace/files/demo.txt": "one"})
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
            handle.write(db, "/workspace/files/demo.txt", "two")
            self.assertTrue(handle.flush())
            reads = self._count_mirror_reads()
            with patch.object(checkpoint, "flush_workspace_mirror", side_effect=AssertionError("not needed")):
                self.assertTrue(handle.flush())
                ref = checkpoint.resolve_workspace_ref_for_flush(1434, tenant_key="test-tenant")
                reads.clear()
                self.assertEqual(checkpoint.run_checkpoint_cycle(ref), (True, False))  # what the worker runs
            self.assertEqual(reads, [])
            # With something to save the flush runs as before.
            handle.write(db, "/workspace/files/demo.txt", "three")
            state = checkpoint.get_workspace_state_store().peek_workspace(1434, tenant_key="test-tenant")
            self.assertTrue(state.dirty)
            self.assertTrue(handle.flush())
            state = checkpoint.get_workspace_state_store().peek_workspace(1434, tenant_key="test-tenant")
            self.assertFalse(state.dirty)
            handle.close(db)

    def test_a_change_inside_a_read_snapshot_starts_from_the_stored_mirror(self) -> None:
        import threading

        from iruka_vfs import service
        from iruka_vfs.mirror.serialization import workspace_read_snapshot

        handle = self._handle(1435, {"/workspace/files/log.txt": "start\n"})
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)

            def other_caller() -> None:
                with self.SessionLocal() as other:
                    handle.append(other, "/workspace/files/log.txt", "other\n")

            with workspace_read_snapshot(1435, tenant_key="test-tenant"):
                self.assertEqual(handle.read_file(db, "/workspace/files/log.txt"), "start\n")
                reads = self._count_mirror_reads()
                self.assertEqual(handle.read_file(db, "/workspace/files/log.txt"), "start\n")
                self.assertIsNotNone(service._get_workspace_mirror(1435, tenant_key="test-tenant"))
                self.assertEqual(reads, [])  # served from the snapshot
                thread = threading.Thread(target=other_caller)
                thread.start()
                thread.join()
                # A change takes the lock and must not build on the snapshot taken before it.
                handle.append(db, "/workspace/files/log.txt", "mine\n")
            self.assertEqual(handle.read_file(db, "/workspace/files/log.txt"), "start\nother\nmine\n")
            handle.close(db)

    def test_a_failed_change_is_not_served_from_the_reused_copy(self) -> None:
        from iruka_vfs import service

        handle = self._handle(1432, {"/workspace/files/demo.txt": "one"})
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)

            def half_done(mirror):
                next(node for node in mirror.nodes.values() if node.name == "demo.txt").content_text = "HALF"
                raise RuntimeError("failed half way")

            def transaction(mirror, _ref):
                with self.assertRaisesRegex(RuntimeError, "half way"):
                    service._mutate_workspace_mirror(1432, tenant_key="test-tenant", mutate=half_done)
                again = service._get_workspace_mirror(1432, tenant_key="test-tenant")
                return next(node for node in again.nodes.values() if node.name == "demo.txt").content_text

            from iruka_vfs.mirror.mutation import execute_workspace_mirror_transaction

            self.assertEqual(
                execute_workspace_mirror_transaction(1432, tenant_key="test-tenant", execute=transaction), "one"
            )
            self.assertEqual(handle.read_file(db, "/workspace/files/demo.txt"), "one")
            handle.close(db)


class LargeNewDirectoryTest(_converged.ConvergedApiTestBase):
    def test_a_new_directory_with_more_new_files_than_one_batch_is_saved(self) -> None:
        from iruka_vfs.service_ops.state import get_workspace_state_store

        handle = self._handle(1611)
        stack = without_background_checkpoints(self.SessionLocal)
        self.addCleanup(stack.close)
        count = constants.MEMORY_CACHE_FLUSH_BATCH * 2 + 20
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
            self.assertEqual(handle.bash(db, "mkdir -p /workspace/files/many/deep")["exit_code"], 0)
            for index in range(count):
                folder = "many/deep" if index % 2 else "many"
                command = f"echo {index} > /workspace/files/{folder}/f{index}.txt"
                self.assertEqual(handle.bash(db, command)["exit_code"], 0)
            # One batch holds MEMORY_CACHE_FLUSH_BATCH nodes. The newest nodes used to go
            # first, so the new directories never made it into a batch with their files.
            for _ in range(8):
                self.assertTrue(handle.flush())
                if not get_workspace_state_store().peek_workspace(1611, tenant_key="test-tenant").dirty:
                    break
            self.assertFalse(get_workspace_state_store().peek_workspace(1611, tenant_key="test-tenant").dirty)
            repositories = self.dependency_resolution.resolve_vfs_repositories()
            stored = [
                node.name
                for node in repositories.node.list_workspace_nodes(db, 1611, "test-tenant")
                if node.node_type == "file" and node.name.startswith("f")
            ]
            self.assertEqual(len(stored), count)
            handle.flush(db)


class CheckpointDebounceTest(_converged.ConvergedApiTestBase):
    def test_a_burst_of_writes_schedules_one_checkpoint(self) -> None:
        from iruka_vfs.service_ops.state import get_workspace_state_store

        handle = self._handle(1441, {"/workspace/files/demo.txt": "one"})
        stack = without_background_checkpoints(self.SessionLocal)
        self.addCleanup(stack.close)
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
            store = get_workspace_state_store()
            ref = store.workspace_ref(mirror=store.get_workspace_mirror(1441, tenant_key="test-tenant"))
            before = time.time()
            handle.write(db, "/workspace/files/demo.txt", "two")
            first = store.get_checkpoint_due_at(ref)
            self.assertGreaterEqual(first, before + constants.VFS_CHECKPOINT_DEBOUNCE_SECONDS - 0.001)
            for index in range(5):
                handle.append(db, "/workspace/files/demo.txt", str(index))
            self.assertEqual(store.get_checkpoint_due_at(ref), first)  # not pushed back, not repeated
            self.assertTrue(handle.flush())


if __name__ == "__main__":
    unittest.main()
