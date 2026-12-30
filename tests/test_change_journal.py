"""Durable, consumer-driven replay on a real SQLite file with Redis fault injection."""
from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import patch
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from iruka_vfs import WorkspaceDurabilityError, change_journal, configure_vfs_dependencies, constants, create_workspace
from iruka_vfs.sqlalchemy_models import VFSChangeCursor, VFSChangeEvent, VFSShellSession, VFSWorkspace
from tests.test_durable_writes import DurableWorkspaceHarness


class ChangeJournalTest(DurableWorkspaceHarness):
    def _cursor(self, name):
        with self.harness.SessionLocal() as own:
            cursor = own.get(VFSChangeCursor, (self.work.workspace_id, self.work.tenant_id, name))
            return cursor.sequence if cursor else None

    def test_live_and_replayed_events_have_the_same_identity_and_order(self):
        live = []
        self.addCleanup(self.work.on_change(live.append))
        self.assertEqual(self.work.read_changes(self.db), [])
        self.work.write(self.db, "note", "private text")
        result = self.work.bash(self.db, "echo line >> note && mv note out && rm out")
        self.assertEqual(result["exit_code"], 0)
        events = self.work.read_changes(self.db, limit=2)
        events += self.work.read_changes(self.db, after=events[-1]["sequence"], limit=2)
        self.assertEqual(events, live)
        self.assertEqual(events, [json.loads(message) for _, message in self.client.published])
        self.assertEqual([e["kind"] for e in events], ["created", "modified", "moved", "deleted"])
        self.assertEqual([e["sequence"] for e in events], [1, 2, 3, 4])
        self.assertEqual(len({e["event_id"] for e in events}), 4)
        self.assertEqual(events[2]["old_path"], "/workspace/note")
        self.assertNotIn("private text", json.dumps(events))
        self.assertEqual(self.work.read_changes(self.db, after=4), [])

    def test_noop_and_rolled_back_changes_do_not_consume_sequence_numbers(self):
        self.work.write(self.db, "files/demo.txt", "seed")
        with patch.object(Session, "commit", side_effect=ConnectionError("no commit")):
            with self.assertRaises(WorkspaceDurabilityError):
                self.work.write(self.db, "gone", "rolled back")
        self.assertEqual(self.work.read_changes(self.db), [])
        with patch.object(constants, "VFS_REDIS_PUBLISH_CHANGES", False):
            self.work.write(self.db, "saved", "ok")
        event, = self.work.read_changes(self.db)
        self.assertEqual((event["sequence"], event["path"]), (1, "/workspace/saved"))

    def test_create_then_remove_in_one_command_journals_both_changes(self):
        result = self.work.bash(self.db, "touch temp && rm temp")
        self.assertEqual(result["exit_code"], 0)
        events = self.work.read_changes(self.db)
        self.assertEqual([(e["sequence"], e["kind"]) for e in events], [(1, "created"), (2, "deleted")])
        self.assertEqual(events, [json.loads(message) for _, message in self.client.published])

    def test_failure_to_insert_events_aborts_the_file_change(self):
        self.work.write(self.db, "files/demo.txt", "previous")
        prior, = self.work.read_changes(self.db)
        before = dict(self.client.store)
        # Exercise a real uniqueness violation after staging the file update.
        with patch.object(change_journal, "uuid4", return_value=UUID(prior["event_id"])):
            with self.assertRaises(WorkspaceDurabilityError) as caught:
                self.work.append(self.db, "files/demo.txt", "+discard")
        self.assertIs(caught.exception.committed, False)
        self.assertEqual(self.client.store, before)
        self.assertEqual(self.work.read_changes(self.db), [prior])
        self.client.store.clear()
        self.assertEqual(self.work.read_file(self.db, "files/demo.txt"), "previous")
        self.work.append(self.db, "files/demo.txt", "+saved")
        self.assertEqual([e["sequence"] for e in self.work.read_changes(self.db)], [1, 2])

    def test_replay_remains_available_when_redis_publication_and_reads_fail(self):
        live = []
        self.addCleanup(self.work.on_change(live.append))
        with patch.object(self.store, "set_workspace_mirror", side_effect=ConnectionError("lost Redis")):
            with self.assertRaises(WorkspaceDurabilityError) as caught:
                self.work.append(self.db, "files/demo.txt", "+one")
        self.assertIs(caught.exception.committed, True)
        self.assertEqual(live, [])
        with patch.object(self.store, "_client", side_effect=ConnectionError("offline")):
            events = self.work.read_changes(self.db)
            self.assertEqual([e["version"] for e in events], [2])
            self.assertEqual(self.work.deliver_changes(self.db, consumer="index", callback=live.append), 1)
            self.assertEqual(live, events)
            self.assertEqual(self.work.deliver_changes(self.db, consumer="index", callback=live.append), 0)
        self.assertEqual(self.work.read_file(self.db, "files/demo.txt"), "seed+one")
        self.assertEqual(self.work.read_changes(self.db), events)

    def test_on_failure_only_successful_callbacks_are_acknowledged(self):
        for i in range(3):
            self.work.append(self.db, "note", str(i))
        seen = []

        def process(event):
            seen.append(event["event_id"])
            if event["sequence"] == 2:
                raise RuntimeError("subscriber unavailable")
            event.clear()  # A callback cannot rewrite the acknowledgement.

        with self.assertRaisesRegex(RuntimeError, "subscriber unavailable"):
            self.work.deliver_changes(self.db, consumer="index", callback=process)
        events = self.work.read_changes(self.db)
        self.assertEqual(seen, [event["event_id"] for event in events[:2]])
        self.assertEqual(self._cursor("index"), 1)
        self.work.close(self.db)
        reopened = create_workspace(workspace=self.work.workspace, workspace_seed=self.work.runtime_seed)
        resumed = []
        self.assertEqual(reopened.deliver_changes(self.db, consumer="index", callback=resumed.append), 2)
        self.assertEqual(resumed, events[1:])
        audit = []
        self.assertEqual(reopened.deliver_changes(self.db, consumer="audit", callback=audit.append, limit=1), 1)
        self.assertEqual(audit, events[:1])
        self.assertEqual((self._cursor("index"), self._cursor("audit")), (3, 1))

    def test_failed_ack_is_replayed_under_the_same_id(self):
        self.work.write(self.db, "note", "one")
        seen = []
        with patch.object(Session, "commit", side_effect=ConnectionError("ack failed")):
            with self.assertRaisesRegex(ConnectionError, "ack failed"):
                self.work.deliver_changes(self.db, consumer="index", callback=seen.append)
        self.assertIsNone(self._cursor("index"))
        self.assertEqual(self.work.deliver_changes(self.db, consumer="index", callback=seen.append), 1)
        self.assertEqual(seen, self.work.read_changes(self.db) * 2)

    def test_callback_can_write_to_the_workspace_and_request_session_stays_private(self):
        self.work.write(self.db, "note", "one")
        pending = VFSWorkspace(tenant_id="test-tenant", runtime_key="unrelated")
        self.db.add(pending)

        def process(event):
            self.work.append(self.db, "note", "two")

        self.assertEqual(self.work.deliver_changes(self.db, consumer="index", callback=process), 1)
        self.assertIn(pending, self.db.new)
        self.db.rollback()
        self.assertEqual(self._cursor("index"), 1)
        self.assertEqual([e["sequence"] for e in self.work.read_changes(self.db)], [1, 2])

    def test_racing_consumers_cannot_move_a_cursor_backwards(self):
        for i in range(3):
            self.work.append(self.db, "note", str(i))
        first = threading.Barrier(2)

        def consume():
            def callback(event):
                if event["sequence"] == 1:
                    first.wait(timeout=5)

            with self.harness.SessionLocal() as db:
                return self.work.deliver_changes(db, consumer="index", callback=callback)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(consume) for _ in range(2)]
            self.assertEqual(sorted(f.result(timeout=10) for f in results), [1, 3])
        self.assertEqual(self._cursor("index"), 3)

    def test_workspace_tenant_and_database_scope_are_isolated(self):
        self.work.write(self.db, "note", "one")
        other = self.harness._workspace(self.db, 913, "seed")
        self.assertEqual(other.read_changes(self.db), [])
        self.assertEqual(change_journal.read_changes(self.db, 912, "wrong-tenant"), [])
        self.assertEqual(other.deliver_changes(self.db, consumer="index", callback=self.fail), 0)
        self.assertEqual(self.work.deliver_changes(self.db, consumer="index", callback=lambda e: None), 1)
        other.write(self.db, "other", "two")
        received = []
        self.assertEqual(other.deliver_changes(self.db, consumer="index", callback=received.append), 1)
        self.assertEqual([(e["sequence"], e["workspace_id"]) for e in received], [(1, 913)])
        with self.harness.OtherSession() as db:
            with self.assertRaises(ValueError):
                self.work.read_changes(db)

    def test_replacing_the_shell_session_preserves_the_journal(self):
        self.work.write(self.db, "note", "one")
        with self.harness.SessionLocal.begin() as own:
            own.scalar(select(VFSShellSession)).status = "closed"
        self.work.refresh(self.db, include_tree=False)
        self.work.append(self.db, "note", "two")
        self.assertEqual([e["sequence"] for e in self.work.read_changes(self.db)], [1, 2])

    def test_workspace_deletion_cascades_to_events_and_consumer_offsets(self):
        with self.harness.SessionLocal.begin() as own:
            own.add(VFSWorkspace(id=997, tenant_id="test-tenant"))
            own.flush()
            own.add(VFSChangeEvent(
                workspace_id=997, tenant_id="test-tenant", sequence=1, event_id="a" * 32, payload={},
            ))
            own.add(VFSChangeCursor(workspace_id=997, tenant_id="test-tenant", sequence=1, consumer="index"))
        with self.harness.SessionLocal.begin() as own:
            own.execute(delete(VFSWorkspace).where(VFSWorkspace.id == 997))
        with self.harness.SessionLocal() as own:
            self.assertIsNone(own.get(VFSChangeEvent, (997, "test-tenant", 1)))
            self.assertIsNone(own.get(VFSChangeCursor, (997, "test-tenant", "index")))

    def test_gap_is_reported_before_any_callback_or_ack(self):
        self.work.write(self.db, "note", "one")
        self.work.append(self.db, "note", "two")
        with self.harness.SessionLocal.begin() as own:
            own.execute(delete(VFSChangeEvent).where(VFSChangeEvent.sequence == 1))
        with self.assertRaisesRegex(RuntimeError, "missing sequence 1"):
            self.work.deliver_changes(self.db, consumer="index", callback=self.fail)
        self.assertIsNone(self._cursor("index"))

    def test_no_cursor_is_written_for_an_empty_page_or_invalid_consumer(self):
        self.assertEqual(self.work.deliver_changes(self.db, consumer="index", callback=self.fail), 0)
        for limit in (0, -1, True, 1.2, 1001):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                self.work.read_changes(self.db, limit=limit)
        for after in (-1, None, 1.1, 2**63):
            with self.subTest(after=after), self.assertRaises(ValueError):
                self.work.read_changes(self.db, after=after)
        for name in ("", " ", None, "a" * 129, "a\x00b"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.work.deliver_changes(self.db, consumer=name, callback=self.fail)
        self.work.write(self.db, "note", "one")

        async def deferred(event):
            self.fail("callback must be synchronous")

        with self.assertRaisesRegex(TypeError, "synchronously"):
            self.work.deliver_changes(self.db, consumer="index", callback=deferred)
        self.assertIsNone(self._cursor("index"))

    def test_ephemeral_mode_does_not_claim_durable_delivery(self):
        configure_vfs_dependencies(replace(
            self.config, durability="background", runtime_profile="ephemeral-redis", repository_backend="memory"
        ))
        with self.assertRaisesRegex(ValueError, "persistent SQL"):
            self.work.read_changes(self.db)
        with self.assertRaisesRegex(ValueError, "persistent SQL"):
            self.work.deliver_changes(self.db, consumer="index", callback=self.fail)
