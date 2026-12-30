"""File history and named-agent state in the same transaction as file contents."""
from __future__ import annotations

import json
from unittest.mock import patch

from sqlalchemy import delete, event, func, select, update
from sqlalchemy.orm import Session

from iruka_vfs import IncompleteWorkspaceSnapshot, WorkspaceDurabilityError, constants, create_workspace
from iruka_vfs.mirror import keys
from iruka_vfs.sqlalchemy_models import VFSFileNode, VFSFileVersion, VFSNamedAgent, VFSShellSession
from iruka_vfs.sqlalchemy_repo import workspace_state
from tests.test_durable_writes import DurableWorkspaceHarness


class DurableStateTest(DurableWorkspaceHarness):
    def setUp(self):
        super().setUp()
        self.history_key = keys.workspace_mirror_history_key(self.store._base_key(self.ref))

    def _versions(self, path="files/demo.txt"):
        entries = self.work.history(self.db, path, include_content=True)
        return [(item["version"], item["content"]) for item in entries]

    def _check_total(self, expected):
        with self.harness.SessionLocal() as db:
            active = db.scalar(select(VFSShellSession).where(VFSShellSession.status == "active"))
            receipt = active.env_json["_iruka_checkpoint_v1"]
            self.assertEqual(receipt["history_chars"], expected)
            self.assertEqual(db.scalar(select(func.sum(VFSFileVersion.char_count))) or 0, expected)

    def test_limits_and_restore_survive_session_replacement_and_close(self):
        with patch.object(constants, "VFS_FILE_HISTORY_MAX_VERSIONS", 2):
            for text in ("二", "三", "四"):
                self.work.write(self.db, "files/demo.txt", text)
        self.assertEqual(self._versions(), [(4, "四"), (3, "三"), (2, "二")])
        self._check_total(2)
        self.assertIsNone(self.client.get(self.history_key))
        self.work.bash(self.db, "cd files", agent="editor")
        with self.harness.SessionLocal.begin() as db:
            db.scalar(select(VFSShellSession)).status = "closed"
        self.work.refresh(self.db, include_tree=False)
        row, seed = self.work.workspace, self.work.runtime_seed
        self.work.close(self.db)
        self.work = create_workspace(workspace=row, workspace_seed=seed)
        self.assertEqual(self.work.bash(self.db, "pwd", agent="editor")["cwd"], "/workspace/files")
        self.work.restore(self.db, "files/demo.txt", 2)
        self.assertEqual(self._versions(), [(5, "二"), (4, "四"), (3, "三"), (2, "二")])
        self._check_total(3)

    def test_budget_evicts_in_write_order_even_with_same_timestamp_and_cross_file_chain(self):
        self.work.write(self.db, "a", "甲乙")
        self.work.write(self.db, "b", "二三")
        with patch.object(constants, "VFS_FILE_HISTORY_MAX_CHARS", 4):
            self.work.bash(self.db, "printf one >| a && printf two >| b && printf last >| a")
            self._check_total(3)
            self.client.store.clear()
            self.assertEqual(self._versions("a"), [(3, "last"), (2, "one")])
            self.assertEqual(self._versions("b"), [(2, "two")])
            self.work.write(self.db, "b", "long enough to skip")
            self.work.write(self.db, "b", "last")
            self.assertEqual(self._versions("b"), [(4, "last"), (2, "two")])
            self._check_total(3)

    def test_history_disabled_does_not_create_rows_and_unlimited_chars_keeps_prior_versions(self):
        with patch.object(constants, "VFS_FILE_HISTORY_MAX_VERSIONS", 0):
            self.work.append(self.db, "files/demo.txt", "+one")
        self.assertEqual(self._versions(), [(2, "seed+one")])
        with patch.object(constants, "VFS_FILE_HISTORY_MAX_CHARS", 0):
            self.work.append(self.db, "files/demo.txt", "+two")
        self._check_total(8)
        self.assertEqual(self._versions()[-1], (2, "seed+one"))

    def test_file_limit_without_delete_returning(self):
        with (
            patch.object(self.harness.engine.dialect, "delete_returning", False),
            patch.object(constants, "VFS_FILE_HISTORY_MAX_VERSIONS", 1),
        ):
            self.work.write(self.db, "files/demo.txt", "one")
            self.work.write(self.db, "files/demo.txt", "two")
        self.assertEqual(self._versions(), [(3, "two"), (2, "one")])
        self._check_total(3)

    def test_no_history_body_in_regular_redis_snapshot_or_metadata_only_sql_read(self):
        self.work.write(self.db, "files/demo.txt", "new")
        self.client.set(self.history_key, "invalid stale history")
        statements = []

        def observe(_, __, statement, *args):
            statements.append(statement.lower())

        event.listen(self.harness.engine, "before_cursor_execute", observe)
        self.addCleanup(event.remove, self.harness.engine, "before_cursor_execute", observe)
        self.assertEqual(self.work.read_file(self.db, "files/demo.txt"), "new")
        self.assertFalse(any("virtual_file_versions" in query for query in statements))
        history = self.work.history(self.db, "files/demo.txt")
        self.assertEqual(history[1]["chars"], 4)
        self.assertNotIn("content", history[1])
        queries = [query for query in statements if "virtual_file_versions" in query]
        self.assertEqual(len(queries), 1)
        self.assertNotIn("content_text", queries[0])
        self.assertEqual(self._versions(), [(2, "new"), (1, "seed")])

    def test_deletion_and_recreation_do_not_revive_history_or_agent_cwd(self):
        self.work.bash(self.db, "cd files && echo more >> demo.txt", agent="editor")
        self._check_total(4)
        self.work.bash(self.db, "rm -r files && mkdir files && touch files/demo.txt")
        self.client.store.clear()
        self.assertEqual(self.work.bash(self.db, "pwd", agent="editor")["cwd"], "/workspace")
        self.assertEqual(self._versions(), [(1, "")])
        self._check_total(0)
        self.work.bash(self.db, "echo one > tmp && echo two >> tmp && rm tmp")
        self._check_total(0)

    def test_named_agent_only_changes_survive_moves_without_creating_file_events(self):
        self.work.bash(self.db, "cd files", agent="alice")
        self.assertEqual(self.work.read_changes(self.db), [])
        self.work.bash(self.db, "mv files notes")
        self.client.store.clear()
        self.assertEqual(self.work.bash(self.db, "pwd", agent="alice")["cwd"], "/workspace/notes")
        self.assertEqual(self.work.bash(self.db, "pwd", agent="bob")["cwd"], "/workspace")
        self.assertEqual(self.work.bash(self.db, "pwd")["cwd"], "/workspace")
        self.assertEqual([item["kind"] for item in self.work.read_changes(self.db)], ["moved"])

    def test_rollback_of_all_auxiliary_state_even_after_sql_inserts(self):
        payloads = []
        self.addCleanup(self.work.on_change(payloads.append))
        with patch.object(Session, "commit", side_effect=ConnectionError("commit unavailable")):
            with self.assertRaises(WorkspaceDurabilityError):
                self.work.bash(self.db, "cd files && echo more >> demo.txt", agent="alice")
        self.client.store.clear()
        self._check_total(0)
        self.assertEqual(self._versions(), [(1, "seed")])
        with self.harness.SessionLocal() as db:
            self.assertIsNone(db.scalar(select(VFSNamedAgent)))
        self.assertEqual(self.work.read_changes(self.db), [])
        self.assertEqual(payloads, [])

    def test_history_retries_if_the_file_commit_changes_while_it_is_loading(self):
        original = workspace_state.read_versions
        calls = []

        def read(*args, **kwargs):
            if not calls:
                self.work.append(self.db, "files/demo.txt", "+second")
            calls.append(1)
            return original(*args, **kwargs)

        with patch.object(workspace_state, "read_versions", read):
            self.assertEqual(self._versions(), [(2, "seed+second"), (1, "seed")])
        self.assertEqual(len(calls), 2)

    def test_refresh_rejects_an_external_version_reset_without_overwriting_history(self):
        self.work.write(self.db, "files/demo.txt", "v2")
        with self.harness.SessionLocal.begin() as db:
            db.execute(update(VFSFileNode).where(VFSFileNode.name == "demo.txt").values(version_no=1))
        with self.assertRaisesRegex(WorkspaceDurabilityError, "version_no"):
            self.work.refresh(self.db, include_tree=False)
        with self.harness.SessionLocal.begin() as db:
            db.execute(update(VFSFileNode).where(VFSFileNode.name == "demo.txt").values(version_no=3))
        self.work.refresh(self.db, include_tree=False)
        self.work.append(self.db, "files/demo.txt", "+v4")
        self.assertEqual(self._versions(), [(4, "v2+v4"), (3, "v2"), (1, "seed")])

    def _legacy_snapshot(self, *, versioned=True):
        self.work.write(self.db, "files/demo.txt", "oversized previous")
        self.work.write(self.db, "files/demo.txt", "latest")
        key = keys.workspace_mirror_key(self.store._base_key(self.ref))
        meta = json.loads(self.client.get(key))
        if not versioned:
            meta.pop("node_snapshot_v1")
            base = keys.workspace_mirror_nodes_key(self.store._base_key(self.ref))
            self.client.set(base, json.dumps(json.loads(self.client.get(base))["nodes"]))
        meta["agents"] = {"alice": {"cwd": meta["path_to_id"]["/workspace/files"]}}
        node_id = meta["path_to_id"]["/workspace/files/demo.txt"]
        self.client.set(key, json.dumps(meta))
        self.client.set(self.history_key, json.dumps({str(node_id): [
            {"version": 1, "content": "seed", "replaced_at": "2025-01-01T00:00:00+00:00"},
            {"version": 2, "content": "oversized previous", "replaced_at": "2025-01-01T00:00:01+00:00"},
        ]}))
        with self.harness.SessionLocal.begin() as db:
            db.execute(delete(VFSFileVersion))
            session = db.scalar(select(VFSShellSession))
            receipt = dict(session.env_json["_iruka_checkpoint_v1"])
            receipt.pop("history_chars")
            session.env_json = {"_iruka_checkpoint_v1": receipt}
        return dict(self.client.store)

    def test_legacy_clean_snapshot_is_imported_only_once_with_matching_sql_receipt(self):
        old = self._legacy_snapshot()
        with patch.object(constants, "VFS_FILE_HISTORY_MAX_CHARS", 5):
            self.work.ensure(self.db, include_tree=False)
        self.assertIsNone(self.client.get(self.history_key))
        self._check_total(4)
        self.assertEqual(self.work.bash(self.db, "pwd", agent="alice")["cwd"], "/workspace/files")
        self.work.bash(self.db, "cd /workspace", agent="alice")
        self.work.append(self.db, "files/demo.txt", "+next")
        self.client.store = old
        self.assertEqual(self._versions(), [(4, "latest+next"), (3, "latest"), (1, "seed")])
        self.assertEqual(self.work.bash(self.db, "pwd", agent="alice")["cwd"], "/workspace")

    def test_upgrade_through_refresh_imports_a_clean_background_snapshot(self):
        self._legacy_snapshot(versioned=False)
        self.work.refresh(self.db, include_tree=False)
        self.client.store.clear()
        self.assertEqual(self._versions()[-1], (1, "seed"))
        self.assertEqual(self.work.bash(self.db, "pwd", agent="alice")["cwd"], "/workspace/files")

    def test_upgrade_through_close_saves_the_legacy_state_before_release(self):
        self._legacy_snapshot()
        row, seed = self.work.workspace, self.work.runtime_seed
        self.work.close(self.db)
        self.work = create_workspace(workspace=row, workspace_seed=seed)
        self.assertEqual(self._versions()[-1], (1, "seed"))
        self.assertEqual(self.work.bash(self.db, "pwd", agent="alice")["cwd"], "/workspace/files")

    def test_corrupt_legacy_history_never_becomes_a_successful_empty_migration(self):
        original = self._legacy_snapshot()
        for corrupt in ('{"1":', '{"1":[{"version":1}]}', '[]'):
            with self.subTest(corrupt=corrupt):
                self.client.set(self.history_key, corrupt)
                with self.assertRaisesRegex(IncompleteWorkspaceSnapshot, "damaged Redis file history"):
                    self.work.ensure(self.db, include_tree=False)
                self.assertEqual(self.client.get(self.history_key), corrupt)
                with self.harness.SessionLocal() as db:
                    self.assertIsNone(db.scalar(select(VFSNamedAgent)))
        self.client.store = original
        self.assertEqual(self._versions()[-1], (1, "seed"))
