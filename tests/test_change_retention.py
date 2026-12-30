"""Retention boundaries, cursor recovery and change delivery racing a SQL trim."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from unittest.mock import patch

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from iruka_vfs import (
    ChangeHistoryExpired,
    WorkspaceDurabilityError,
    change_journal,
    configure_vfs_dependencies,
    constants,
)
from iruka_vfs.sqlalchemy_models import VFSChangeCursor, VFSChangeEvent, VFSShellSession
from tests.test_durable_writes import DurableWorkspaceHarness


class ChangeRetentionTest(DurableWorkspaceHarness):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(constants, "VFS_CHANGE_JOURNAL_MAX_EVENTS", 3))

    def _append(self, count=1):
        for _ in range(count):
            self.work.append(self.db, "note", "x")

    def _expired(self, consumer="index"):
        with self.assertRaises(ChangeHistoryExpired) as result:
            self.work.deliver_changes(self.db, consumer=consumer, callback=self.fail)
        return result.exception

    def _sequences(self):
        with self.harness.SessionLocal() as db:
            return list(db.scalars(select(VFSChangeEvent.sequence).where(
                VFSChangeEvent.workspace_id == self.work.workspace_id,
            ).order_by(VFSChangeEvent.sequence)))

    def _cursor(self, consumer="index"):
        with self.harness.SessionLocal() as db:
            row = db.get(VFSChangeCursor, (self.work.workspace_id, self.work.tenant_id, consumer))
            return row.sequence if row else None

    def test_reads_report_the_window_and_do_not_advance_any_consumer(self):
        self._append(3)
        self.assertEqual([event["sequence"] for event in self.work.read_changes(self.db)], [1, 2, 3])
        self._append(2)
        with self.assertRaises(ChangeHistoryExpired) as caught:
            self.work.read_changes(self.db, after=1, limit=1)
        expired = caught.exception
        self.assertEqual((expired.after, expired.earliest_sequence, expired.latest_sequence), (1, 3, 5))
        self.assertIsNone(expired.consumer)
        self.assertEqual(self._sequences(), [3, 4, 5])
        events = self.work.read_changes(self.db, after=expired.earliest_sequence - 1, limit=2)
        self.assertEqual([event["sequence"] for event in events], [3, 4])
        with self.assertRaisesRegex(ValueError, "named consumer"):
            self.work.recover_change_cursor(self.db, expired=expired, resume_from="earliest")
        self.assertIsNone(self._cursor())

    def test_slow_consumer_needs_explicit_recovery_and_can_replay_every_retained_event(self):
        self._append(2)
        self.work.deliver_changes(self.db, consumer="index", callback=lambda event: None, limit=1)
        self._append(3)
        expired = self._expired()
        self.assertEqual((expired.consumer, expired.after, self._cursor()), ("index", 1, 1))
        with patch.object(self.store, "_client", side_effect=ConnectionError("offline")):
            target = self.work.recover_change_cursor(self.db, expired=expired, resume_from="earliest")
            seen = []
            self.assertEqual(target, 2)
            self.assertEqual(self.work.deliver_changes(self.db, consumer="index", callback=seen.append), 3)
        self.assertEqual([event["sequence"] for event in seen], [3, 4, 5])
        self.assertEqual(self._cursor(), 5)
        self.assertEqual(self._expired("other").after, 0)

    def test_latest_resumes_from_the_observed_tail_even_when_rebuilding_takes_time(self):
        self._append(4)
        expired = self._expired()
        self._append()
        self.assertEqual(self.work.recover_change_cursor(self.db, expired=expired, resume_from="latest"), 4)
        received = []
        self.work.deliver_changes(self.db, consumer="index", callback=received.append)
        self.assertEqual([event["sequence"] for event in received], [5])
        with self.assertRaisesRegex(RuntimeError, "progress changed"):
            self.work.recover_change_cursor(self.db, expired=expired, resume_from="earliest")
        self.assertEqual(self._cursor(), 5)

    def test_background_delivery_is_bounded_before_flush_and_never_repeated_by_flush(self):
        from tests.support import without_background_checkpoints

        configure_vfs_dependencies(replace(self.config, durability="background"))
        self.enterContext(without_background_checkpoints(self.harness.SessionLocal))
        live = []
        self.addCleanup(self.work.on_change(live.append))
        self._append(5)
        self.assertNotIn("note", self._stored())
        expired = self._expired()
        self.assertEqual(self.work.recover_change_cursor(self.db, expired=expired, resume_from="earliest"), 2)
        delivered = []
        self.work.deliver_changes(self.db, consumer="index", callback=delivered.append)
        self.assertEqual(len(live), 5)
        self.assertEqual(delivered, live[-3:])
        self.assertTrue(self.work.flush(self.db))
        self.assertEqual(self.work.read_changes(self.db, after=2), delivered)
        self.assertEqual(self.work.deliver_changes(self.db, consumer="index", callback=self.fail), 0)

    def test_moved_window_requires_renewed_acceptance_of_the_gap(self):
        self._append(4)
        first = self._expired()
        self._append()
        with self.assertRaises(ChangeHistoryExpired) as refreshed:
            self.work.recover_change_cursor(self.db, expired=first, resume_from="earliest")
        self.assertEqual(refreshed.exception.earliest_sequence, 3)
        self._append(2)
        with self.assertRaises(ChangeHistoryExpired) as newer:
            self.work.recover_change_cursor(self.db, expired=first, resume_from="latest")
        self.assertEqual(newer.exception.latest_sequence, 7)
        self.assertIsNone(self._cursor())

    def test_replaced_journal_at_the_same_sequences_refuses_a_stale_recovery(self):
        self._append(4)
        expired = self._expired()
        with self.harness.SessionLocal.begin() as db:
            db.scalar(select(VFSChangeEvent).where(VFSChangeEvent.sequence == 4)).event_id = "f" * 32
        with self.assertRaisesRegex(RuntimeError, "replaced"):
            self.work.recover_change_cursor(self.db, expired=expired, resume_from="latest")
        self.assertIsNone(self._cursor())

    def test_postgresql_retention_and_recovery_on_the_upgrade_schema(self):
        from iruka_vfs import build_workspace_seed, create_workspace
        from iruka_vfs.sqlalchemy_models import VFSWorkspace
        from tests.test_durable_writes_integration import DurableWritesIntegrationTest

        fixture = DurableWritesIntegrationTest()
        self.addCleanup(fixture.doCleanups)
        fixture._setup_postgres()
        with Session(fixture.engine, expire_on_commit=False) as db:
            row = db.get(VFSWorkspace, 1)
            seed = build_workspace_seed(runtime_key=row.runtime_key, tenant_id=row.tenant_id, workspace_files={})
            work = create_workspace(workspace=row, workspace_seed=seed)
            for i in range(5):
                work.append(db, "note", str(i))
            with self.assertRaises(ChangeHistoryExpired) as caught:
                work.deliver_changes(db, consumer="index", callback=self.fail)
            expired = caught.exception
            self.assertEqual((expired.earliest_sequence, expired.latest_sequence), (3, 5))
            self.assertEqual(work.recover_change_cursor(db, expired=expired, resume_from="earliest"), 2)
            delivered = []
            work.deliver_changes(db, consumer="index", callback=delivered.append)
            self.assertEqual([event["sequence"] for event in delivered], [3, 4, 5])

    def test_competing_recoveries_never_move_a_cursor_backwards(self):
        self._append(4)
        expired = self._expired()
        ready = Barrier(2)

        def recover(strategy):
            with self.harness.SessionLocal() as db:
                ready.wait(timeout=5)
                try:
                    return self.work.recover_change_cursor(db, expired=expired, resume_from=strategy)
                except RuntimeError as exc:
                    self.assertIn("progress changed", str(exc))
                    return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(recover, ["earliest", "latest"]))
        self.assertEqual(results.count(None), 1)
        self.assertEqual(self._cursor(), next(value for value in results if value is not None))

    def test_trim_during_a_callback_requires_recovery_and_cannot_ack_the_missing_event(self):
        self._append(3)
        seen = []

        def handle(event):
            seen.append(event["sequence"])
            self._append()

        with self.assertRaises(ChangeHistoryExpired) as caught:
            self.work.deliver_changes(self.db, consumer="index", callback=handle)
        self.assertEqual(seen, [1])
        self.assertEqual(caught.exception.earliest_sequence, 2)
        self.assertIsNone(self._cursor())

    def test_retention_disabled_restored_or_reduced_does_not_reset_sequence_numbers(self):
        self._append(5)
        with patch.object(constants, "VFS_CHANGE_JOURNAL_MAX_EVENTS", 0):
            self._append(3)
            self.assertEqual(self._sequences(), [3, 4, 5, 6, 7, 8])
            self.assertEqual(self._expired().earliest_sequence, 3)
        with patch.object(constants, "VFS_CHANGE_JOURNAL_MAX_EVENTS", 1):
            self._append()
            self.assertEqual(self._sequences(), [9])
        with self.harness.SessionLocal.begin() as db:
            db.scalar(select(VFSShellSession)).status = "closed"
        self.work.refresh(self.db, include_tree=False)
        self._append()
        self.assertEqual(self._sequences(), [9, 10])

    def test_corruption_inside_or_at_the_front_of_the_window_is_not_expiry(self):
        self._append(5)
        with self.harness.SessionLocal.begin() as db:
            db.execute(delete(VFSChangeEvent).where(VFSChangeEvent.sequence == 4))
        with self.assertRaisesRegex(RuntimeError, "missing sequence 4") as gap:
            self.work.read_changes(self.db, after=2)
        self.assertNotIsInstance(gap.exception, ChangeHistoryExpired)
        with self.assertRaisesRegex(RuntimeError, "missing sequence 4"):
            self.work.deliver_changes(self.db, consumer="index", callback=self.fail)
        with self.harness.SessionLocal.begin() as db:
            db.execute(delete(VFSChangeEvent).where(VFSChangeEvent.sequence == 3))
        with self.assertRaisesRegex(RuntimeError, "missing sequence 3"):
            self.work.deliver_changes(self.db, consumer="index", callback=self.fail)
        self.assertIsNone(self._cursor())

    def test_rollback_restores_evicted_events_and_retention_boundary(self):
        self._append(3)
        previous = self.work.read_changes(self.db)
        with patch.object(Session, "commit", side_effect=ConnectionError("lost database")):
            with self.assertRaises(WorkspaceDurabilityError):
                self._append()
        self.assertEqual(self.work.read_changes(self.db), previous)
        self._append()
        self.assertEqual(self._sequences(), [2, 3, 4])
        self.assertEqual(self._expired().earliest_sequence, 2)

    def test_one_batch_larger_than_the_window_keeps_original_event_ids_and_order(self):
        mirror = self.store.load_workspace_mirror(self.ref)
        mirror.pending_events = [
            {"workspace_id": mirror.workspace_id, "tenant_id": mirror.tenant_key,
             "kind": "created", "path": f"/{index}", "event_id": f"{index:032x}"}
            for index in range(1010)
        ]
        with self.harness.SessionLocal.begin() as db:
            session = db.get(VFSShellSession, mirror.session_id)
            change_journal.append_changes(db, mirror, session)
        self.assertEqual(self._sequences(), [1008, 1009, 1010])
        self.assertEqual(mirror.pending_events[0]["sequence"], 1)
        self.assertEqual(self.work.read_changes(self.db, after=1007), mirror.pending_events[-3:])
        self.assertEqual(self._expired().earliest_sequence, 1008)

    def test_other_workspace_and_unrelated_host_transaction_are_untouched(self):
        other = self.harness._workspace(self.db, 913, "seed")
        other.append(self.db, "other", "y")
        self._append(5)
        self.assertEqual([event["sequence"] for event in other.read_changes(self.db)], [1])
        expired = self._expired()
        with self.assertRaises(ValueError):
            other.recover_change_cursor(self.db, expired=expired, resume_from="latest")
        with self.assertRaises(ValueError):
            self.work.recover_change_cursor(self.db, expired=expired, resume_from="reset")
        self.work.workspace.status = "pending"
        self.work.recover_change_cursor(self.db, expired=expired, resume_from="latest")
        self.assertIn(self.work.workspace, self.db.dirty)
        self.db.rollback()
        self.assertEqual(self._cursor(), 5)
