"""Reject mixed Redis generations before they can replace the SQL recovery record."""
from __future__ import annotations

import json
from dataclasses import replace
from unittest.mock import patch

from iruka_vfs import configure_vfs_dependencies, constants
from iruka_vfs.errors import IncompleteWorkspaceSnapshot
from iruka_vfs.mirror import keys
from tests.support import without_background_checkpoints
from tests.test_durable_writes import DurableWorkspaceHarness
from tests.test_redis_shards import _HashRedis


class BackgroundIntegrityTest(DurableWorkspaceHarness):
    def setUp(self):
        super().setUp()
        configure_vfs_dependencies(replace(self.config, durability="background"))
        self.enterContext(without_background_checkpoints(self.harness.SessionLocal))
        self.client = _HashRedis()
        self.work = self.harness._workspace(self.db, 920, "seed")
        self.ref = self.store.peek_workspace(920, tenant_key="test-tenant").ref
        base = self.store._base_key(self.ref)
        self.meta = keys.workspace_mirror_key(base)
        self.nodes = keys.workspace_mirror_nodes_key(base)
        self.delta = keys.workspace_mirror_dirty_nodes_key(base)
        self.history = keys.workspace_mirror_history_key(base)
        self.path = "files/demo.txt"

    def _versions(self):
        return [row["content"] for row in self.work.history(self.db, self.path, include_content=True)]

    def test_same_node_id_in_a_previous_delta_cannot_replace_a_later_edit(self):
        self.work.append(self.db, self.path, "A")
        previous = self.client.get(self.delta)
        self.work.append(self.db, self.path, "B")
        current = self.client.get(self.delta)
        self.assertEqual(json.loads(previous).keys(), json.loads(current).keys())
        self.client.set(self.delta, previous)
        with self.assertRaisesRegex(IncompleteWorkspaceSnapshot, "pending node updates"):
            self.work.flush()
        with self.assertRaisesRegex(IncompleteWorkspaceSnapshot, "pending node updates"):
            self.work.append(self.db, self.path, "C")
        self.work.refresh(self.db, include_tree=False)
        self.assertEqual(self._versions(), ["seedAB", "seedA", "seed"])
        self.assertTrue(self.work.flush())
        with self.harness.SessionLocal() as db:
            self.assertEqual(self.harness._files(db, 920), {"demo.txt": "seedAB"})

    def test_missing_invalid_or_old_history_is_not_an_empty_history(self):
        self.work.write(self.db, self.path, "first")
        previous = self.client.get(self.history)
        self.work.write(self.db, self.path, "second")
        for invalid in (previous, "{}", "{", None):
            with self.subTest(invalid=invalid):
                if invalid is None:
                    self.client.delete(self.history)
                else:
                    self.client.set(self.history, invalid)
                with self.assertRaisesRegex(IncompleteWorkspaceSnapshot, "file history"):
                    self.work.flush()
                with self.assertRaisesRegex(IncompleteWorkspaceSnapshot, "file history"):
                    self.work.write(self.db, self.path, "third")
        self.work.refresh(self.db, include_tree=False)
        self.assertEqual(self._versions(), ["second", "first", "seed"])
        self.assertTrue(self.work.flush())
        self.assertEqual(self._versions(), ["second", "first", "seed"])

    def test_stale_base_and_resurrected_delta_are_detected_on_clean_snapshots(self):
        old_base = self.client.get(self.nodes)
        self.work.append(self.db, self.path, "A")
        old_delta = self.client.get(self.delta)
        self.assertTrue(self.work.flush())
        self.client.set(self.nodes, old_base)
        with self.assertRaisesRegex(IncompleteWorkspaceSnapshot, "node snapshot"):
            self.work.read_file(self.db, self.path)
        self.work.refresh(self.db, include_tree=False)
        self.assertEqual(self.work.read_file(self.db, self.path), "seedA")
        self.client.set(self.delta, old_delta)
        with self.assertRaisesRegex(IncompleteWorkspaceSnapshot, "pending node updates"):
            self.store.load_workspace_mirror(self.ref)

    def test_legacy_snapshot_is_bound_to_all_reused_keys_on_next_publication(self):
        self.work.append(self.db, self.path, "!")
        meta = json.loads(self.client.get(self.meta))
        meta.pop("redis_parts_v1")
        self.client.set(self.meta, json.dumps(meta))
        mirror = self.store.load_workspace_mirror(self.ref)
        self.store.set_workspace_metadata(mirror)
        self.assertEqual(self._versions(), ["seed!", "seed"])
        self.client.delete(self.history)
        with self.assertRaisesRegex(IncompleteWorkspaceSnapshot, "file history"):
            self.store.load_workspace_mirror(self.ref)

    def test_sharded_tree_also_protects_history_and_republishes_if_it_expires_mid_write(self):
        with patch.object(constants, "VFS_REDIS_SHARD_MIN_NODES", 1):
            self.work.append(self.db, self.path, "A")
            self.assertIn("shards_v1", json.loads(self.client.get(self.meta)))
            mirror = self.store.load_workspace_mirror(self.ref)
            self.client.delete(self.history)
            with self.assertRaisesRegex(IncompleteWorkspaceSnapshot, "file history"):
                self.store.load_workspace_mirror(self.ref)
            # The validated copy held by a writer still contains every version.
            self.store.set_workspace_metadata(mirror)
            self.assertEqual(self._versions(), ["seedA", "seed"])
            self.assertTrue(self.work.flush())
