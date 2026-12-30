"""Ambiguous checkpoint outcomes, with a real SQL transaction and a Redis test double."""
from __future__ import annotations

import json
import random
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import patch

from sqlalchemy import event, select

from iruka_vfs import configure_vfs_dependencies, create_workspace, workspace_mirror
from iruka_vfs.dependencies import get_vfs_dependencies
from iruka_vfs.mirror import checkpoint, keys
from iruka_vfs.mirror.serialization import workspace_read_snapshot
from iruka_vfs.sqlalchemy_models import VFSFileNode, VFSShellSession, VFSWorkspace
from iruka_vfs.workspace_state_store import RedisWorkspaceStateStore
from tests import test_hardening
from tests.support import InMemoryRedis, without_background_checkpoints


class RecoverCheckpointTest(unittest.TestCase):
    def setUp(self):
        from iruka_vfs.integrations.agent import shell

        self.harness = test_hardening.TwoDatabasesTest()
        self.harness.setUp()
        self.addCleanup(self.harness.doCleanups)
        self.addCleanup(self.harness.tearDown)
        self.client = InMemoryRedis()
        self.store = RedisWorkspaceStateStore(redis_client_factory=lambda: self.client)
        configure_vfs_dependencies(replace(
            get_vfs_dependencies(), workspace_state_backend="redis", workspace_state_store=self.store
        ))
        self.enterContext(without_background_checkpoints(self.harness.SessionLocal))
        self.enterContext(patch.object(shell, "ensure_async_log_worker"))
        self.enterContext(patch.object(shell, "enqueue_virtual_command_log"))
        self.db = self.enterContext(self.harness.SessionLocal())
        self.work = self.harness._workspace(self.db, 321, "seed")
        self.ref = checkpoint.resolve_workspace_ref_for_flush(321, tenant_key="test-tenant")

    def _command(self, command, **kwargs):
        result = self.work.bash(self.db, command, **kwargs)
        self.assertEqual(result["exit_code"], 0, result["stderr"])
        return result["stdout"]

    def _stored(self):
        with self.harness.SessionLocal() as other:
            return self.harness._files(other, 321)

    def _lose_confirmation(self):
        with patch.object(workspace_mirror, "set_workspace_mirror", side_effect=ConnectionError("lost EXEC")):
            with self.assertRaisesRegex(ConnectionError, "lost EXEC"):
                self.work.flush()
        return self.store.load_workspace_mirror(self.ref).pending_checkpoint_id

    def test_repeated_loss_of_confirmation_preserves_history_cwds_and_tree(self):
        recovered = checkpoint.runtime_state.mem_cache_metrics["checkpoint_recovered"]
        self.work.write(self.db, "docs/sub/new", "version one")
        self.work.append(self.db, "docs/sub/new", " + two")
        self._command("cd docs/sub", agent="writer")
        self._command("cd docs")
        with workspace_read_snapshot(321, tenant_key=self.ref.tenant_key, scope_key=self.ref.scope_key):
            pending = self._lose_confirmation()
            self.assertTrue(pending)
            self.assertEqual(self._lose_confirmation(), pending)
            self.assertEqual(self._stored(), {"demo.txt": "seed", "new": "version one + two"})
        self._command("mv sub renamed")
        self.work.append(self.db, "docs/renamed/new", " + three")
        self.assertTrue(self.work.flush())
        self.assertEqual(checkpoint.runtime_state.mem_cache_metrics["checkpoint_recovered"], recovered + 1)
        self.assertEqual(self._command("pwd", agent="writer"), "/workspace/docs/renamed")
        self.assertEqual(self._command("pwd"), "/workspace/docs")
        expected = ["version one + two + three", "version one + two", "version one"]
        history = self.work.history(self.db, "docs/renamed/new", include_content=True)
        self.assertEqual([version["content"] for version in history][:3], expected)
        mirror = self.store.load_workspace_mirror(self.ref)
        self.assertTrue(all(key > 0 for key in mirror.nodes))
        self.assertIsNone(mirror.pending_checkpoint_id)
        self.work.refresh(self.db, include_tree=False)
        self.assertEqual(self.work.read_directory(self.db, "docs"), {"/workspace/docs/renamed/new": expected[0]})

    def test_replay_respects_the_original_batch_when_the_limit_changes(self):
        for i in range(5):
            self.work.write(self.db, f"parent/sub/file{i}", str(i))
        with patch.object(checkpoint, "MEMORY_CACHE_FLUSH_BATCH", 1):
            first = self._lose_confirmation()
        with patch.object(checkpoint, "MEMORY_CACHE_FLUSH_BATCH", 3):
            self.assertEqual(checkpoint.run_checkpoint_cycle(self.ref), (True, True))
            mirror = self.store.load_workspace_mirror(self.ref)
            self.assertGreater(mirror.path_to_id["/workspace/parent"], 0)
            self.assertLess(mirror.path_to_id["/workspace/parent/sub"], 0)
            second = self._lose_confirmation()
            self.assertNotEqual(first, second)
        self.assertTrue(self.work.flush())
        self.assertEqual(self._stored(), {"demo.txt": "seed", **{f"file{i}": str(i) for i in range(5)}})

    def test_mixed_edits_around_interrupted_saves_match_a_plain_file_map(self):
        rng = random.Random(220942)
        expected = {"/workspace/files/demo.txt": "seed"}
        paths = [f"/workspace/p{x}/d{z}/file{y}" for x in range(4) for y in range(4) for z in range(2)]

        def edit():
            path = rng.choice(paths)
            op = rng.randrange(5)
            if path in expected and op == 0:
                self._command(f"rm {path}")
                del expected[path]
            elif path in expected and op == 1:
                dest = rng.choice(paths)
                if dest not in expected:
                    self._command(f"mkdir -p {dest.rsplit('/', 1)[0]} && mv {path} {dest}")
                    expected[dest] = expected.pop(path)
                else:
                    self.work.append(self.db, path, "++")
                    expected[path] += "++"
            elif path in expected and op == 2:
                folder = path.rsplit("/", 1)[0]
                self._command(f"rm -r {folder}")
                for name in list(expected):
                    if name.startswith(folder + "/"):
                        del expected[name]
            elif op == 3:
                self.work.append(self.db, path, "文")
                expected[path] = expected.get(path, "") + "文"
            else:
                self.work.write(self.db, path, f"version {cycle}")
                expected[path] = f"version {cycle}"

        for cycle in range(12):
            with self.subTest(cycle=cycle):
                for _ in range(rng.randint(1, 7)):
                    edit()
                with patch.object(checkpoint, "MEMORY_CACHE_FLUSH_BATCH", rng.choice([1, 2, 4, 64])):
                    pending = self._lose_confirmation()
                    if cycle % 3 == 0:
                        self.assertEqual(self._lose_confirmation(), pending)
                for _ in range(rng.randint(1, 6)):
                    edit()
                self.assertEqual(self.work.read_directory(self.db, "."), expected)
                with patch.object(checkpoint, "MEMORY_CACHE_FLUSH_BATCH", rng.choice([1, 2, 4, 64])):
                    self.assertTrue(self.work.flush())
                self.assertEqual(self.work.read_directory(self.db, "."), expected)
                self.work.refresh(self.db, include_tree=False)
                self.assertEqual(self.work.read_directory(self.db, "."), expected)

    def test_deleting_and_reusing_a_whole_pending_subtree(self):
        self.work.write(self.db, "tmp/x/a", "old")
        self.work.write(self.db, "tmp/b", "gone")
        self._lose_confirmation()
        self._command("rm -r tmp && mkdir tmp && echo replacement > tmp/b")
        self.assertTrue(self.work.flush())
        self.assertEqual(self._stored(), {"demo.txt": "seed", "b": "replacement\n"})
        self.work.refresh(self.db, include_tree=False)
        self.assertEqual(self.work.read_directory(self.db, "tmp"), {"/workspace/tmp/b": "replacement\n"})

    def test_commit_returned_an_error_even_though_the_database_saved_the_batch(self):
        from sqlalchemy.orm import Session

        self.work.write(self.db, "private", "do not copy into receipts")
        commit = Session.commit

        def ambiguous(session):
            commit(session)
            raise ConnectionError("database reply lost")

        with patch.object(Session, "commit", ambiguous):
            self.assertFalse(self.work.flush())
        self.assertEqual(self._stored()["private"], "do not copy into receipts")
        with self.harness.SessionLocal() as other:
            env = other.scalar(select(VFSShellSession)).env_json
            self.assertEqual(env["PWD"], "/workspace")
            self.assertNotIn("do not copy", json.dumps(env))
            self.assertNotIn("_iruka_checkpoint_v1", other.get(VFSWorkspace, 321).metadata_json)
        self.assertTrue(self.work.flush())
        self.assertIsNone(self.store.get_error_payload(self.ref))

    def test_rolled_back_attempt_cannot_reuse_an_earlier_receipt(self):
        from sqlalchemy.orm import Session

        self.work.write(self.db, "first", "kept")
        self.assertTrue(self.work.flush())
        self.work.write(self.db, "second", "retry")
        with patch.object(Session, "commit", side_effect=ConnectionError("never committed")):
            self.assertFalse(self.work.flush())
        self.assertNotIn("second", self._stored())
        self.work.append(self.db, "second", " later")
        self.assertTrue(self.work.flush())
        self.assertEqual(self._stored(), {"demo.txt": "seed", "first": "kept", "second": "retry later"})

    def test_old_dirty_backup_cannot_overwrite_a_more_recent_sql_commit(self):
        self.work.write(self.db, "files/demo.txt", "first")
        before_first_commit = dict(self.client.store)
        self.assertTrue(self.work.flush())
        self.work.write(self.db, "files/demo.txt", "second")
        after_first_commit = dict(self.client.store)
        self.assertTrue(self.work.flush())
        self.work.write(self.db, "files/demo.txt", "latest")
        self.assertTrue(self.work.flush())
        for backup in (before_first_commit, after_first_commit):
            self.client.store = backup
            self.assertFalse(self.work.flush())
            self.assertIn("stale checkpoint baseline", self.store.get_error_payload(self.ref)["error_message"])
            self.assertEqual(self._stored()["demo.txt"], "latest")
            self.assertTrue(self.store.peek_workspace(321, tenant_key=self.ref.tenant_key).dirty)
            self.work.refresh(self.db, include_tree=False)
            self.assertEqual(self.work.read_file(self.db, "files/demo.txt"), "latest")

    def test_path_swap_and_deletion_are_not_performed_twice(self):
        self.work.write(self.db, "a", "A")
        self.work.write(self.db, "b", "B")
        self.assertTrue(self.work.flush())
        self._command("mv a c && mv b a && mv c b && rm files/demo.txt")
        self._lose_confirmation()
        self.assertEqual(self._stored(), {"a": "B", "b": "A"})
        self.work.write(self.db, "files/demo.txt", "new contents")
        self.assertTrue(self.work.flush())
        self.assertEqual(self._stored(), {"a": "B", "b": "A", "demo.txt": "new contents"})

    def test_recovery_fails_if_the_committed_row_has_disappeared(self):
        self.work.write(self.db, "new", "live")
        self._lose_confirmation()
        with self.harness.SessionLocal() as other:
            node = other.scalar(select(VFSFileNode).where(VFSFileNode.name == "new"))
            other.delete(node)
            other.commit()
        self.assertFalse(self.work.flush())
        self.assertEqual(self.work.read_file(self.db, "new"), "live")
        self.assertTrue(self.store.load_workspace_mirror(self.ref).pending_checkpoint_id)

    def test_refresh_after_lease_loss_waits_for_the_in_flight_sql_commit(self):
        self._assert_refresh_waits_for_commit(deferred=False)

    def test_refresh_waits_for_commit_in_an_already_open_sqlite_transaction(self):
        self._assert_refresh_waits_for_commit(deferred=True)

    def _assert_refresh_waits_for_commit(self, *, deferred):
        from iruka_vfs.mirror import mutation

        self.work.write(self.db, "late", "committing")
        worker = self.enterContext(ThreadPoolExecutor(max_workers=1))
        refreshing = threading.Event()
        origin = threading.get_ident()
        successors = []

        def refresh():
            with self.harness.SessionLocal() as request:
                row = request.get(VFSWorkspace, 321)
                other = create_workspace(workspace=row, workspace_seed=self.work.workspace_seed)
                other.refresh(request, include_tree=False)

        def begin_deferred(conn):
            # Reproduce sqlite3 autocommit=False on Python 3.11 as well.
            if not conn.connection.driver_connection.in_transaction:
                conn.exec_driver_sql("BEGIN DEFERRED")

        def observe_sql(conn, cursor, statement, *args):
            if threading.get_ident() != origin and statement.startswith(("BEGIN IMMEDIATE", "UPDATE ")):
                refreshing.set()

        def hand_off_lease(_session):
            self.client.locks.clear()
            successors.append(worker.submit(refresh))
            # If refresh skipped the lock it will already be done. Let the
            # commit proceed so the assertions below see the stale mirror.
            successors[-1].add_done_callback(lambda _: refreshing.set())
            if not refreshing.wait(5):
                raise AssertionError("refresh did not serialize with the pending commit")

        if deferred:
            event.listen(self.harness.engine, "begin", begin_deferred)
        event.listen(self.harness.engine, "before_cursor_execute", observe_sql)
        event.listen(self.harness.SessionLocal, "before_commit", hand_off_lease, once=True)
        try:
            with patch.object(mutation, "renew_workspace_lock", lambda lock: lock._lock in self.client.locks.values()):
                self.assertFalse(self.work.flush())
                successors[0].result(timeout=10)
        finally:
            if deferred:
                event.remove(self.harness.engine, "begin", begin_deferred)
            event.remove(self.harness.engine, "before_cursor_execute", observe_sql)
            event.remove(self.harness.SessionLocal, "before_commit", hand_off_lease)
        self.assertEqual(self._stored()["late"], "committing")
        self.assertEqual(self.work.read_file(self.db, "late"), "committing")
        self.assertFalse(self.work.write(self.db, "late", "continued")["created"])
        self.assertTrue(self.work.flush())
        self.assertEqual(self._stored()["late"], "continued")

    def test_missing_dirty_metadata_cannot_report_success_or_bootstrap_over_unsaved_data(self):
        from iruka_vfs.errors import IncompleteWorkspaceSnapshot

        self.work.append(self.db, "files/demo.txt", "+unsaved")
        base = self.store._base_key(self.ref)
        meta = keys.workspace_mirror_key(base)
        original = self.client.get(meta)
        delta = self.client.get(keys.workspace_mirror_dirty_nodes_key(base))
        self.client.delete(meta)
        self.client.set(keys.workspace_due_key(base), "0")
        self.store.requeue_overdue_checkpoints(overdue_seconds=0)
        for operation in (
            self.work.flush, lambda: self.work.read_file(self.db, "files/demo.txt"),
            lambda: self.work.write(self.db, "new", "change"), lambda: self.store.load_workspace_mirror(self.ref),
        ):
            with self.assertRaisesRegex(IncompleteWorkspaceSnapshot, "dirty workspace"):
                operation()
        self.assertEqual(self.client.get(keys.workspace_mirror_dirty_nodes_key(base)), delta)
        self.assertEqual(self.store.get_dirty_workspace_count(), 1)
        self.assertEqual(self._stored()["demo.txt"], "seed")
        self.client.set(meta, original)
        self.assertTrue(self.work.flush())
        self.assertEqual(self._stored()["demo.txt"], "seed+unsaved")

    def test_missing_delta_cannot_acknowledge_the_old_base_as_a_new_write(self):
        self.work.write(self.db, "other", "previous")
        self.assertTrue(self.work.flush())
        self.work.write(self.db, "other", "changed")
        self.work.write(self.db, "files/demo.txt", "updated")
        key = keys.workspace_mirror_dirty_nodes_key(self.store._base_key(self.ref))
        raw = self.client.get(key)
        self.assertTrue(raw)
        self.client.delete(key)
        with self.assertRaisesRegex(ValueError, "pending node updates"):
            self.work.flush()
        self.assertEqual(self._stored()["demo.txt"], "seed")
        partial = json.loads(raw)
        self.assertEqual(len(partial), 2)
        partial.popitem()
        self.client.set(key, json.dumps(partial))
        with self.assertRaisesRegex(ValueError, "pending node updates"):
            self.work.flush()
        self.assertEqual(self._stored()["other"], "previous")
        self.client.set(key, raw)
        self.assertTrue(self.work.flush())
        self.assertEqual(self._stored()["demo.txt"], "updated")
        self.assertEqual(self._stored()["other"], "changed")

    def test_delayed_failure_report_cannot_dead_letter_a_successful_save(self):
        self.work.write(self.db, "queued", "first")
        self.assertTrue(self.work.flush())
        with patch.object(checkpoint, "VFS_CHECKPOINT_MAX_FAILURES", 1):
            checkpoint._after_failed_cycle(self.store, self.ref)
        self.assertIsNone(self.store.get_dead_letter_payload(self.ref))
        self.assertEqual(self.store.list_dead_letter_refs(), [])
        self.work.append(self.db, "queued", "+second")
        self.assertIsNotNone(self.store.get_checkpoint_due_at(self.ref))
        self.assertTrue(self.work.flush())
        self.assertEqual(self._stored()["queued"], "first+second")

    def test_interrupted_dead_letter_publication_leaves_no_phantom_entry(self):
        self.work.write(self.db, "queued", "first")
        transaction = self.client.pipeline()
        with (
            patch.object(checkpoint, "VFS_CHECKPOINT_MAX_FAILURES", 1),
            patch.object(self.client, "pipeline", return_value=transaction),
            patch.object(transaction, "execute", side_effect=ConnectionError("before EXEC")),
            self.assertRaisesRegex(ConnectionError, "before EXEC"),
        ):
            checkpoint._record_checkpoint_failure(self.ref, reason="offline", error_payload={})
        self.assertIsNone(self.store.get_dead_letter_payload(self.ref))
        self.assertEqual(self.store.get_dead_letter_count(), 0)
        self.assertTrue(self.work.flush())
        self.assertEqual(self._stored()["queued"], "first")

    def test_stale_retry_list_cannot_reinstate_a_cleared_dead_letter(self):
        self.work.write(self.db, "queued", "first")
        with patch.object(checkpoint, "VFS_CHECKPOINT_MAX_FAILURES", 1):
            checkpoint._record_checkpoint_failure(self.ref, reason="offline", error_payload={})
        listed = self.store.list_dead_letter_refs()
        self.assertEqual(listed, [self.ref])
        self.assertTrue(self.work.flush())
        with patch.object(self.store, "list_dead_letter_refs", return_value=listed):
            checkpoint._retry_dead_letters(self.store)
        self.assertIsNone(self.store.get_dead_letter_payload(self.ref))
        self.work.append(self.db, "queued", "+second")
        self.assertIsNotNone(self.store.get_checkpoint_due_at(self.ref))
        self.assertTrue(self.work.flush())
        self.assertEqual(self._stored()["queued"], "first+second")

    def test_interrupted_clean_exec_does_not_block_next_write(self):
        self.work.write(self.db, "queued", "first")
        with patch.object(checkpoint, "VFS_CHECKPOINT_MAX_FAILURES", 1):
            checkpoint._record_checkpoint_failure(self.ref, reason="offline", error_payload={})
        with patch.object(self.store, "clear_error_payload", side_effect=ConnectionError("lost reply")):
            with self.assertRaisesRegex(ConnectionError, "lost reply"):
                self.work.flush()
        self.assertEqual(self._stored()["queued"], "first")
        self.assertIsNone(self.store.get_dead_letter_payload(self.ref))
        self.assertEqual(self.store.list_dead_letter_refs(), [])
        self.work.append(self.db, "queued", "+second")
        self.assertIsNotNone(self.store.get_checkpoint_due_at(self.ref))
        self.assertTrue(self.work.flush())
        self.assertEqual(self._stored()["queued"], "first+second")

    def test_queue_outage_while_recording_failure_does_not_kill_worker(self):
        class StopWorker(BaseException):
            pass

        self.work.write(self.db, "queued", "online again")
        with (
            patch.object(self.store, "pop_checkpoint", side_effect=[self.ref, StopWorker()]) as pop,
            patch.object(self.store, "get_dead_letter_payload", side_effect=ConnectionError("offline")),
            patch.object(self.store, "set_error_payload", side_effect=ConnectionError("offline")),
            patch.object(checkpoint.runtime_state.checkpoint_exiting, "wait", return_value=False) as backoff,
            self.assertLogs(checkpoint.logger, level="ERROR"),
            self.assertRaises(StopWorker),
        ):
            checkpoint.workspace_checkpoint_worker()
        self.assertEqual(pop.call_count, 2)
        backoff.assert_called_once()
        self.assertTrue(self.work.flush())
        self.assertEqual(self._stored()["queued"], "online again")

    def test_flush_ignores_clean_read_snapshot_after_another_writer(self):
        def write():
            with self.harness.SessionLocal() as db:
                self.work.write(db, "new", "another thread")

        with workspace_read_snapshot(321, tenant_key=self.ref.tenant_key, scope_key=self.ref.scope_key):
            self.assertEqual(self.work.read_file(self.db, "files/demo.txt"), "seed")
            with ThreadPoolExecutor(max_workers=1) as worker:
                worker.submit(write).result(timeout=5)
            self.assertTrue(self.work.flush())
            self.assertEqual(self._stored()["new"], "another thread")

    def test_orphan_scan_finds_a_write_when_the_process_stops_just_after_exec(self):
        real = self.client.pipeline

        def interrupt(**kwargs):
            pipeline = real(**kwargs)
            execute = pipeline.execute

            def fail():
                execute()
                raise ConnectionError("lost response")

            pipeline.execute = fail
            return pipeline

        from iruka_vfs.errors import WorkspaceDurabilityError

        with patch.object(self.client, "pipeline", interrupt):
            with self.assertRaises(WorkspaceDurabilityError) as raised:
                self.work.write(self.db, "late", "unscheduled")
        self.assertIs(raised.exception.committed, True)
        self.assertIsInstance(raised.exception.__cause__, ConnectionError)
        self.assertEqual(self.store.get_dirty_workspace_count(), 1)
        self.assertFalse(self.client.queues.get(keys.workspace_queue_key()))
        self.store.requeue_overdue_checkpoints(overdue_seconds=0)
        self.assertEqual(self.store.requeue_overdue_checkpoints(overdue_seconds=0), 1)
        self.assertEqual(self.store.pop_checkpoint(1), self.ref)
        self.assertTrue(self.work.flush())
        self.assertEqual(self._stored()["late"], "unscheduled")
