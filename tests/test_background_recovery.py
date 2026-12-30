"""SQL and Redis may lose acknowledgments independently between checkpoints."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import patch

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from iruka_vfs import (
    ChangeHistoryExpired, WorkspaceDurabilityError, configure_vfs_dependencies, constants,
    create_workspace, retry_dead_letter_workspace, workspace_mirror,
)
from iruka_vfs.errors import WorkspaceRowsMissing
from iruka_vfs.mirror import checkpoint
from iruka_vfs.sqlalchemy_models import (
    VFSBackgroundNode, VFSBackgroundWrite, VFSShellCommand, VFSShellSession, VFSWorkspace,
)
from tests.support import InMemoryRedis, without_background_checkpoints
from tests.test_durable_writes import DurableWorkspaceHarness

PATH = "files/demo.txt"


class BackgroundRecoveryTest(DurableWorkspaceHarness):
    def setUp(self):
        super().setUp()
        self.background = replace(self.config, durability="background")
        self._background()
        self.work.ensure(self.db, include_tree=False)

    def _background(self):
        configure_vfs_dependencies(self.background)
        self.suspended = self.enterContext(without_background_checkpoints(self.harness.SessionLocal))

    def _pending(self):
        with self.harness.SessionLocal() as observer:
            return observer.scalars(select(VFSBackgroundWrite)).one_or_none()

    def _versions(self, path=PATH):
        return [v["content"] for v in self.work.history(self.db, path, include_content=True)]

    def test_both_old_clean_and_old_dirty_backups_recover_after_publication_failure(self):
        clean = dict(self.client.store)
        self.work.append(self.db, PATH, "1")
        dirty = dict(self.client.store)
        token = self._pending().generation
        with patch.object(self.store, "set_workspace_mirror", side_effect=ConnectionError("before EXEC")):
            with self.assertRaises(WorkspaceDurabilityError) as err:
                self.work.bash(self.db, "echo 2 >> files/demo.txt")
        self.assertIs(err.exception.committed, True)
        self.assertNotEqual(token, self._pending().generation)
        events = self.work.read_changes(self.db)
        self.assertEqual([event["sequence"] for event in events], [1, 2])
        for backup in (clean, dirty):
            self.client.store = dict(backup)
            self.assertEqual(self._versions(), ["seed12\n", "seed1", "seed"])
            self.assertEqual(self._stored()["demo.txt"], "seed")
            self.assertEqual(self.work.read_changes(self.db), events)
        self.client.store = dirty
        self.assertTrue(self.work.flush())
        self.assertEqual(self._stored()["demo.txt"], "seed12\n")
        self.assertIsNone(self._pending())
        with self.harness.SessionLocal() as observer:
            self.assertEqual(observer.scalars(select(VFSShellCommand.raw_cmd)).all(), ["echo 2 >> files/demo.txt"])

    def test_flush_and_close_replay_after_redis_loss_without_a_prior_read(self):
        self.work.append(self.db, PATH, "1")
        self.client = InMemoryRedis()
        self.assertTrue(self.work.flush())
        self.assertEqual(self._stored()["demo.txt"], "seed1")
        self.assertIsNone(self._pending())
        self._assert_clean()
        self.work.append(self.db, PATH, "2")
        self.client = InMemoryRedis()
        self.work.close(self.db)
        self.assertEqual(self._stored()["demo.txt"], "seed12")
        self.assertIsNone(self._pending())

    def test_rollback_and_unknown_commit_do_not_replace_the_callers_transaction(self):
        self.db.add(VFSWorkspace(tenant_id="test-tenant", runtime_key="host", metadata_json={}))
        real_commit = Session.commit

        def lost_ack(own):
            real_commit(own)
            raise ConnectionError("lost reply")

        with patch.object(Session, "commit", lost_ack):
            with self.assertRaises(WorkspaceDurabilityError) as err:
                self.work.append(self.db, PATH, "1")
        self.assertIsNone(err.exception.committed)
        self.assertEqual(self._versions(), ["seed1", "seed"])
        with patch("iruka_vfs.change_journal.append_changes", side_effect=RuntimeError("out of space")):
            with self.assertRaises(WorkspaceDurabilityError) as err:
                self.work.append(self.db, PATH, "2")
        self.assertIs(err.exception.committed, False)
        self.client = InMemoryRedis()
        self.assertEqual(self._versions(), ["seed1", "seed"])
        self.assertEqual(len(self.work.read_changes(self.db)), 1)
        self.assertEqual(len(self.db.new), 1)
        self.assertTrue(self.work.flush())
        self.assertEqual(len(self.db.new), 1)

    def test_redis_loss_between_every_batch_preserves_remaps_history_cwd_and_deletes(self):
        self.work.write(self.db, "a/b/leaf", "first")
        self.work.append(self.db, "a/b/leaf", "+second")
        self.work.bash(self.db, "cd a/b", agent="writer")
        self.work.bash(self.db, "rm files/demo.txt")
        self.work.bash(self.db, "cd a")
        with patch.object(checkpoint, "MEMORY_CACHE_FLUSH_BATCH", 1):
            with patch.object(workspace_mirror, "set_workspace_mirror", side_effect=ConnectionError("lost EXEC")):
                with self.assertRaisesRegex(ConnectionError, "lost EXEC"):
                    self.work.flush()
            self.client = InMemoryRedis()
            self.assertEqual(self._versions("a/b/leaf"), ["first+second", "first"])
            self.work.append(self.db, "a/b/leaf", "+third")
            before = self.work.read_changes(self.db)
            for _ in range(10):
                if self._pending() is None:
                    break
                self.assertTrue(checkpoint.run_checkpoint_cycle(self.ref)[0])
                self.client = InMemoryRedis()
                self.assertEqual(self.work.read_directory(self.db, "."), {"/workspace/a/b/leaf": "first+second+third"})
        self.assertIsNone(self._pending())
        self.assertEqual(self._versions("a/b/leaf"), ["first+second+third", "first+second", "first"])
        self.assertEqual(self.work.bash(self.db, "pwd", agent="writer")["stdout"], "/workspace/a/b")
        self.assertEqual(self.work.bash(self.db, "pwd")["stdout"], "/workspace/a")
        self.assertEqual(self.work.read_changes(self.db), before)
        self.assertEqual(self._stored(), {"leaf": "first+second+third"})

    def test_refresh_overlays_pending_state_and_keeps_the_checkpoint_scheduled(self):
        self.work.append(self.db, PATH, "1")
        self.client = InMemoryRedis()
        self.work.refresh(self.db, include_tree=False)
        self.assertEqual(self._versions(), ["seed1", "seed"])
        self.assertEqual(self.store.get_dirty_workspace_count(), 1)
        self.assertIsNotNone(self.store.get_checkpoint_due_at(self.ref))
        self.assertTrue(self.work.flush())

    def test_missing_recovery_row_blocks_cold_reads_and_flush(self):
        self.work.write(self.db, "unconfirmed", "cannot silently discard")
        with self.harness.SessionLocal() as other:
            other.execute(delete(VFSBackgroundWrite))
            other.commit()
        self.client = InMemoryRedis()
        self.assertFalse(self.work.flush())
        with self.assertRaisesRegex(WorkspaceRowsMissing, "SQL background record"):
            self.work.read_file(self.db, "unconfirmed")

    def test_switching_profiles_preserves_history_and_rejects_pending_writes_even_after_redis_loss(self):
        self.suspended.close()
        configure_vfs_dependencies(self.config)
        self.work.append(self.db, PATH, "1")
        self.assertTrue(self.work.flush())
        clean = dict(self.client.store)
        self._background()
        self.assertEqual(self._versions(), ["seed1", "seed"])
        self.work.append(self.db, PATH, "2")
        self.suspended.close()
        configure_vfs_dependencies(self.config)
        self.client.store = clean
        with self.assertRaisesRegex(WorkspaceDurabilityError, "background"):
            self.work.read_file(self.db, PATH)
        self.client = InMemoryRedis()
        self.assertFalse(self.work.flush(self.db))
        with self.assertRaisesRegex(WorkspaceDurabilityError, "background"):
            self.work.read_file(self.db, PATH)
        self._background()
        self.assertTrue(self.work.flush(self.db))
        self.suspended.close()
        configure_vfs_dependencies(self.config)
        self.assertEqual(self._versions(), ["seed12", "seed1", "seed"])

    def test_flush_verifies_sql_when_redis_disappears_after_preflight(self):
        self.work.append(self.db, PATH, "1")
        run_cycle = checkpoint.run_checkpoint_cycle
        calls = []

        def lose_once(ref):
            if not calls:
                self.client = InMemoryRedis()
            calls.append(ref)
            return run_cycle(ref)

        with patch.object(checkpoint, "run_checkpoint_cycle", lose_once):
            self.assertTrue(self.work.flush())
        self.assertEqual(len(calls), 2)
        self.assertIsNone(self._pending())
        self.assertEqual(self._stored()["demo.txt"], "seed1")

    def test_restored_clean_backup_cannot_hide_a_cold_seed_addition(self):
        before = dict(self.client.store)
        self.client = InMemoryRedis()
        seed = replace(self.work.workspace_seed, workspace_files={"added": "new"})
        opened = create_workspace(workspace=self.work.workspace, workspace_seed=seed)
        opened.ensure(self.db, include_tree=False)
        self.client.store = before
        self.assertEqual(self.work.read_file(self.db, "added"), "new")
        self.assertFalse(self.work.write(self.db, "added", "updated")["created"])
        self.assertTrue(self.work.flush())
        self.assertEqual(self._stored()["added"], "updated")

    def test_closed_sql_session_cannot_hide_its_pending_record_from_either_profile(self):
        self.work.append(self.db, PATH, "1")
        with self.harness.SessionLocal() as other:
            session = other.get(VFSShellSession, self._pending().session_id)
            session.status = "closed"
            other.commit()
        self.client = InMemoryRedis()
        for config in (self.background, self.config):
            configure_vfs_dependencies(config)
            with self.subTest(durability=config.durability):
                self.assertFalse(self.work.flush(self.db))
                with self.assertRaisesRegex(WorkspaceRowsMissing, "lost its original"):
                    self.work.read_file(self.db, PATH)
                self.assertIsNotNone(self._pending())

    def test_pending_record_reuses_committed_versions_and_preserves_the_retained_window(self):
        body = "unique prior body" * 3000
        self.work.write(self.db, PATH, body)
        self.work.write(self.db, PATH, "saved")
        self.assertTrue(self.work.flush())
        self.work.write(self.db, PATH, "pending")
        self.assertNotIn(body, str(self._pending().payload))
        self.client = InMemoryRedis()
        self.assertEqual(self._versions(), ["pending", "saved", body, "seed"])
        self.assertTrue(self.work.flush())
        self.client = InMemoryRedis()
        self.assertEqual(self._versions(), ["pending", "saved", body, "seed"])

    def test_first_interrupted_checkpoint_can_be_followed_by_a_new_edit(self):
        self.work.append(self.db, PATH, "1")
        with patch.object(Session, "commit", side_effect=ConnectionError("before commit")):
            self.assertFalse(self.work.flush())
        self.work.append(self.db, PATH, "2")
        self.client = InMemoryRedis()
        self.assertTrue(self.work.flush())
        self.assertEqual(self._stored()["demo.txt"], "seed12")

    def test_backlog_is_one_shrinking_record_and_checkpoints_never_reemit_events(self):
        count = 135
        with patch.object(constants, "VFS_CHANGE_JOURNAL_MAX_EVENTS", 25):
            for i in range(count):
                self.work.write(self.db, f"batch/part-{i}", f"value-{i}")
        with self.assertRaises(ChangeHistoryExpired) as caught:
            self.work.read_changes(self.db)
        first = caught.exception.earliest_sequence
        retained = self.work.read_changes(self.db, after=first - 1)
        self.assertEqual(len(retained), 25)
        self.assertEqual(retained[-1]["path"], f"/workspace/batch/part-{count - 1}")
        with patch.object(checkpoint, "MEMORY_CACHE_FLUSH_BATCH", 50):
            for remaining in (136, 86, 36):
                # one_or_none() also guards against accumulating per-edit records
                row = self._pending()
                self.assertEqual(len(row.payload["nodes"]), remaining)
                self.client = InMemoryRedis()
                self.assertEqual(self.work.read_file(self.db, "batch/part-0"), "value-0")
                self.assertEqual(checkpoint.run_checkpoint_cycle(self.ref), (True, remaining > 50))
        self.assertIsNone(self._pending())
        self.assertEqual(self.work.read_changes(self.db, after=first - 1), retained)
        self.assertEqual(self._stored(), {"demo.txt": "seed", **{f"part-{i}": f"value-{i}" for i in range(count)}})

    def test_restore_between_validation_and_read_cannot_change_the_selected_snapshot(self):
        from iruka_vfs.mirror import background

        backup = dict(self.client.store)
        self.work.append(self.db, PATH, "latest")
        validate = background.validate_background

        def restore_after_check(*args):
            state = validate(*args)
            self.client.store = backup
            return state

        with patch.object(background, "validate_background", restore_after_check):
            self.assertEqual(self.work.read_file(self.db, PATH), "seedlatest")
        self.assertEqual(self._versions(), ["seedlatest", "seed"])

    def test_concurrent_commands_and_checkpoints_preserve_all_acknowledged_writes(self):
        def commands(worker):
            ids = []
            with self.harness.SessionLocal() as db:
                work = create_workspace(workspace=db.get(VFSWorkspace, 912), workspace_seed=self.work.runtime_seed)
                for index in range(6):
                    result = work.bash(db, f"echo {worker}-{index} >> transcript", guidance="compact")
                    self.assertEqual(result["exit_code"], 0)
                    ids.append(result["command_id"])
                    if index == 2:
                        self.assertTrue(checkpoint.run_checkpoint_cycle(self.ref)[0])
            return ids

        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = [key for batch in pool.map(commands, range(4)) for key in batch]
        self.client = InMemoryRedis()
        self.assertTrue(self.work.flush())
        expected = [f"{worker}-{index}" for worker in range(4) for index in range(6)]
        self.assertCountEqual(self._stored()["transcript"].splitlines(), expected)
        self.assertEqual(len(set(ids)), 24)
        with self.harness.SessionLocal() as observer:
            self.assertCountEqual(observer.scalars(select(VFSShellCommand.id)), ids)
        # The first redirection creates the empty target before appending.
        events = self.work.read_changes(self.db)
        self.assertEqual([e["kind"] for e in events], ["created"] + ["modified"] * 24)
        self.assertEqual([(e["sequence"], e["version"]) for e in events], [(i, i) for i in range(1, 26)])

    def test_restored_dead_letter_retries_the_latest_sql_generation(self):
        self.work.append(self.db, PATH, "one")
        with patch.object(checkpoint, "VFS_CHECKPOINT_MAX_FAILURES", 1):
            failed, _ = checkpoint._record_checkpoint_failure(
                self.ref, reason="worker-exception", error_payload={"error_message": "database unavailable"}
            )
            self.assertTrue(failed)
        older = dict(self.client.store)
        self.work.append(self.db, PATH, "two")
        self.client.store = older
        self.assertTrue(retry_dead_letter_workspace(912)["flushed"])
        self.assertEqual(self.store.get_dead_letter_count(), 0)
        self.assertIsNone(self._pending())
        self.assertEqual(self._stored()["demo.txt"], "seedonetwo")

    def test_incremental_backlog_tracks_rewrites_moves_deletions_and_rollback(self):
        from tests.test_redis_shards import _HashRedis

        self.client = _HashRedis()
        for i in range(35):
            self.work.write(self.db, f"batch/item{i}", "x" * 8192)
        self.assertTrue(self._pending().payload["incremental"])
        self.assertNotIn("x" * 100, str(self._pending().payload))
        self.work.bash(self.db, "mv batch/item3 moved && rm batch/item4 && touch batch/item5")
        self.work.write(self.db, "moved", "kept")
        with patch.object(Session, "commit", side_effect=RuntimeError("abort")):
            with self.assertRaises(WorkspaceDurabilityError):
                self.work.bash(self.db, "echo lost >> moved && rm batch/item6")
        self.client = _HashRedis()
        self.assertEqual(self._versions("moved"), ["kept", "x" * 8192])
        self.assertEqual(self.work.read_file(self.db, "batch/item6"), "x" * 8192)
        self.assertNotIn("/workspace/batch/item4", self.work.read_directory(self.db, "."))
        self.assertTrue(self.work.flush())
        self.assertEqual(self._stored()["moved"], "kept")
        with self.harness.SessionLocal() as db:
            self.assertIsNone(db.scalar(select(VFSBackgroundNode.node_id)))

    def test_missing_incremental_node_never_recovers_as_an_empty_file(self):
        for i in range(20):
            self.work.write(self.db, f"item{i}", "body")
        with self.harness.SessionLocal() as db:
            db.execute(delete(VFSBackgroundNode).where(VFSBackgroundNode.node_id == -1))
            db.commit()
        self.client = InMemoryRedis()
        with self.assertRaisesRegex(WorkspaceRowsMissing, "incomplete node updates"):
            self.work.read_file(self.db, "item0")
        self.assertFalse(self.work.flush())
