from __future__ import annotations

import json
import unittest
from unittest.mock import patch

import iruka_vfs
from iruka_vfs import build_workspace_seed, constants, create_workspace
from iruka_vfs.limits import WorkspaceLimitError
from iruka_vfs.sqlalchemy_models import VFSWorkspace
from tests import test_ephemeral_redis_flow as _redis_harness
from tests import test_workspace_converged_api as _converged
from tests.support import without_background_checkpoints

DEMO = "/workspace/files/demo.txt"


class FileHistoryTest(_converged.ConvergedApiTestBase):
    def test_history_lists_versions_newest_first(self) -> None:
        handle = self._handle(1201, {DEMO: "one"})
        with self.SessionLocal() as db:
            self.assertEqual(handle.history(db, DEMO), [{"version": 1, "current": True, "chars": 3}])
            handle.write(db, DEMO, "two!")
            handle.edit(db, DEMO, "two!", "three")
            versions = handle.history(db, DEMO)
            self.assertEqual([entry["version"] for entry in versions], [3, 2, 1])
            self.assertEqual([entry["current"] for entry in versions], [True, False, False])
            self.assertEqual([entry["chars"] for entry in versions], [5, 4, 3])
            self.assertNotIn("content", versions[1])
            self.assertTrue(versions[1]["replaced_at"])
            with_content = handle.history(db, DEMO, include_content=True)
            self.assertEqual([entry["content"] for entry in with_content], ["three", "two!", "one"])

    def test_restore_writes_the_old_content_as_a_new_version(self) -> None:
        handle = self._handle(1202, {DEMO: "one"})
        with self.SessionLocal() as db:
            handle.write(db, DEMO, "two")
            result = handle.restore(db, DEMO, 1)
            self.assertEqual(
                result, {"operation": "restore", "path": DEMO, "version": 3, "restored_from": 1, "changed": True}
            )
            self.assertEqual(handle.read_file(db, DEMO), "one")
            # The restore is a write like any other, so it can be undone too.
            self.assertEqual(handle.restore(db, DEMO, 2)["version"], 4)
            self.assertEqual(handle.read_file(db, DEMO), "two")
            self.assertEqual(self._mode(db, handle), "host")

    def test_restore_of_the_current_or_an_unknown_version(self) -> None:
        handle = self._handle(1203, {DEMO: "one"})
        with self.SessionLocal() as db:
            handle.write(db, DEMO, "two")
            self.assertFalse(handle.restore(db, DEMO, 2)["changed"])
            self.assertEqual(len(handle.history(db, DEMO)), 2)
            with self.assertRaisesRegex(LookupError, "available: 2, 1"):
                handle.restore(db, DEMO, 9)
            with self.assertRaises(FileNotFoundError):
                handle.history(db, "/workspace/files/missing.txt")
            with self.assertRaises(FileNotFoundError):
                handle.restore(db, "/workspace/files/missing.txt", 1)

    def test_agent_edits_are_remembered(self) -> None:
        handle = self._handle(1204, {DEMO: "hello world"})
        with self.SessionLocal() as db:
            with handle.agent_session(db, guidance="compact") as shell:
                shell.run(f"edit {DEMO} --find world --replace there")
                shell.run(f"echo ' again' >> {DEMO}")
            self.assertEqual(len(handle.history(db, DEMO)), 3)
            handle.restore(db, DEMO, 1)
            self.assertEqual(handle.read_file(db, DEMO), "hello world")

    def test_a_write_that_changes_nothing_adds_no_entry(self) -> None:
        handle = self._handle(1205, {DEMO: "same"})
        with self.SessionLocal() as db:
            handle.write(db, DEMO, "same")
            handle.run(db, f"echo -n same > {DEMO}")
            self.assertEqual(len(handle.history(db, DEMO)), 1)

    def test_version_and_size_caps(self) -> None:
        handle = self._handle(1206, {DEMO: "v1", "/workspace/files/other.txt": "o1"})
        with self.SessionLocal() as db:
            with patch.object(constants, "VFS_FILE_HISTORY_MAX_VERSIONS", 2):
                for text in ("v2", "v3", "v4"):
                    handle.write(db, DEMO, text)
                self.assertEqual([entry["version"] for entry in handle.history(db, DEMO)], [4, 3, 2])
            with patch.object(constants, "VFS_FILE_HISTORY_MAX_CHARS", 5):
                # v2 and v3 (4 characters) are held; adding o1 makes 6, so the oldest goes.
                handle.write(db, "/workspace/files/other.txt", "o2")
                self.assertEqual([entry["version"] for entry in handle.history(db, DEMO)], [4, 3])
                self.assertEqual(len(handle.history(db, "/workspace/files/other.txt")), 2)
                # One version larger than the whole budget is not kept at all.
                handle.write(db, DEMO, "x" * 50)
                handle.write(db, DEMO, "short")
                self.assertNotIn(50, [entry["chars"] for entry in handle.history(db, DEMO)[1:]])

    def test_history_can_be_switched_off(self) -> None:
        handle = self._handle(1207, {DEMO: "one"})
        with self.SessionLocal() as db, patch.object(constants, "VFS_FILE_HISTORY_MAX_VERSIONS", 0):
            handle.write(db, DEMO, "two")
            self.assertEqual(len(handle.history(db, DEMO)), 1)

    def test_history_of_a_new_file_survives_its_first_checkpoint(self) -> None:
        handle = self._handle(1208)
        stack = without_background_checkpoints(self.SessionLocal)
        self.addCleanup(stack.close)
        path = "/workspace/notes/new.md"
        with self.SessionLocal() as db:
            handle.write(db, path, "draft")
            handle.write(db, path, "final")
            self.assertTrue(handle.flush())  # the file gets its real id here
            self.assertEqual([entry["content"] for entry in handle.history(db, path, include_content=True)], ["final", "draft"])
            handle.restore(db, path, 1)
            self.assertEqual(handle.read_file(db, path), "draft")

    def test_deleting_a_file_forgets_its_history(self) -> None:
        handle = self._handle(1209, {DEMO: "one"})
        with self.SessionLocal() as db:
            handle.write(db, DEMO, "two")
            self.assertEqual(handle.run(db, f"rm {DEMO}")["exit_code"], 0)
            handle.write(db, DEMO, "fresh")
            self.assertEqual(len(handle.history(db, DEMO)), 1)


class ChangeEventsTest(_converged.ConvergedApiTestBase):
    def _listen(self, handle=None, **filters) -> list[dict]:
        events: list[dict] = []
        if handle is not None:
            remove = handle.on_change(events.append)
        else:
            remove = iruka_vfs.add_change_listener(events.append, **filters)
        self.addCleanup(remove)
        return events

    def test_host_and_agent_changes_are_reported(self) -> None:
        handle = self._handle(1221, {DEMO: "one"})
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
            events = self._listen(handle)
            handle.write(db, "/workspace/notes/a.md", "a")
            handle.append(db, "/workspace/notes/a.md", "b")
            handle.edit(db, DEMO, "one", "two")
            with handle.agent_session(db, guidance="compact") as shell:
                self.assertEqual(shell.run("mv /workspace/notes/a.md /workspace/notes/b.md")["exit_code"], 0)
                self.assertEqual(shell.run(f"rm {DEMO}")["exit_code"], 0)
        summary = [(event["kind"], event["path"], event["node_type"], event["version"]) for event in events]
        self.assertEqual(
            summary,
            [
                ("created", "/workspace/notes", "dir", 1),
                ("created", "/workspace/notes/a.md", "file", 1),
                ("modified", "/workspace/notes/a.md", "file", 2),
                ("modified", DEMO, "file", 2),
                ("moved", "/workspace/notes/b.md", "file", 3),
                ("deleted", DEMO, "file", None),
            ],
        )
        self.assertEqual(events[4]["old_path"], "/workspace/notes/a.md")
        self.assertEqual({event["workspace_id"] for event in events}, {1221})
        self.assertEqual({event["tenant_id"] for event in events}, {"test-tenant"})

    def test_listeners_are_filtered_and_removable(self) -> None:
        first, second = self._handle(1222), self._handle(1223)
        with self.SessionLocal() as db:
            first.ensure(db, include_tree=False)
            second.ensure(db, include_tree=False)
            everything = self._listen()
            only_first = self._listen(first)
            other_tenant = self._listen(tenant_id="someone-else")
            stopped: list[dict] = []
            iruka_vfs.add_change_listener(stopped.append)()
            first.write(db, DEMO, "1")
            second.write(db, DEMO, "2")
        self.assertEqual([event["workspace_id"] for event in everything], [1222, 1223])
        self.assertEqual([event["workspace_id"] for event in only_first], [1222])
        self.assertEqual(other_tenant, [])
        self.assertEqual(stopped, [])

    def test_a_failing_listener_does_not_break_the_write(self) -> None:
        handle = self._handle(1224, {DEMO: "one"})

        def broken(_event) -> None:
            raise RuntimeError("listener bug")

        self.addCleanup(handle.on_change(broken))
        events = self._listen(handle)
        with self.SessionLocal() as db, self.assertLogs("iruka_vfs.change_events", level="ERROR"):
            handle.write(db, DEMO, "two")
            self.assertEqual(handle.read_file(db, DEMO), "two")
        self.assertEqual(len(events), 1)

    def test_a_refused_write_reports_nothing(self) -> None:
        handle = self._handle(1225, {DEMO: "one"})
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
            events = self._listen(handle)
            with patch.object(constants, "VFS_MAX_WORKSPACE_BYTES", 5):
                with self.assertRaises(WorkspaceLimitError):
                    handle.write(db, DEMO, "much too long")
            self.assertEqual(events, [])
            handle.write(db, DEMO, "ok")
        self.assertEqual([event["kind"] for event in events], ["modified"])

    def test_bootstrap_and_reads_report_nothing(self) -> None:
        events = self._listen()
        handle = self._handle(1226, {DEMO: "one"})
        with self.SessionLocal() as db:
            handle.read_file(db, DEMO)
            handle.run(db, f"cat {DEMO}")
        self.assertEqual([event for event in events if event["workspace_id"] == 1226], [])


class RedisHistoryAndEventsTest(unittest.TestCase):
    """History and events through the in-memory fake Redis."""

    def setUp(self) -> None:
        _redis_harness.EphemeralRedisFlowTest.setUp(self)
        stack = without_background_checkpoints(self.SessionLocal)
        self.addCleanup(stack.close)

    def tearDown(self) -> None:
        _redis_harness.EphemeralRedisFlowTest.tearDown(self)

    def _handle(self, workspace_id: int):
        key = f"runtime:history-{workspace_id}"
        row = VFSWorkspace(id=workspace_id, tenant_id="test-tenant", runtime_key=key, metadata_json={})
        seed = build_workspace_seed(runtime_key=key, tenant_id="test-tenant", workspace_files={DEMO: "one"})
        return create_workspace(workspace=row, tenant_id="test-tenant", workspace_seed=seed)

    def _history_keys(self, workspace_id: int) -> list[str]:
        return [
            key for key in self.redis_client.store if f":workspace:{workspace_id}:" in key and key.endswith(":mirror-history")
        ]

    def test_history_is_stored_in_redis_and_follows_the_mirror_ttl(self) -> None:
        handle = self._handle(1231)
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
            self.assertEqual(self._history_keys(1231), [])
            handle.write(db, DEMO, "two")
            handle.write(db, "/workspace/notes/new.md", "draft")
            handle.write(db, "/workspace/notes/new.md", "final")
            (history_key,) = self._history_keys(1231)
            self.assertEqual(self.redis_client.ttl(history_key), -1)
            self.assertTrue(handle.flush())
            self.assertEqual(self.redis_client.ttl(history_key), constants.VFS_REDIS_MIRROR_TTL_SECONDS)
            self.assertEqual(
                [entry["content"] for entry in handle.history(db, "/workspace/notes/new.md", include_content=True)],
                ["final", "draft"],
            )
            handle.restore(db, DEMO, 1)
            self.assertEqual(handle.read_file(db, DEMO), "one")
            handle.close(db)
            self.assertEqual(self._history_keys(1231), [])

    def test_changes_are_published_on_the_channel(self) -> None:
        handle = self._handle(1232)
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
            self.redis_client.__dict__["published"] = []
            handle.write(db, DEMO, "two")
            published = list(self.redis_client.__dict__["published"])
            self.assertEqual([channel for channel, _ in published], [iruka_vfs.workspace_changes_channel()])
            self.assertEqual(iruka_vfs.workspace_changes_channel(), "test:vfs:changes")
            event = json.loads(published[0][1])
            self.assertEqual(
                event,
                {
                    "workspace_id": 1232,
                    "tenant_id": "test-tenant",
                    "kind": "modified",
                    "path": DEMO,
                    "node_type": "file",
                    "version": 2,
                },
            )
            with patch.object(constants, "VFS_REDIS_PUBLISH_CHANGES", False):
                handle.write(db, DEMO, "three")
            self.assertEqual(len(self.redis_client.__dict__["published"]), 1)
            handle.close(db)


if __name__ == "__main__":
    unittest.main()
