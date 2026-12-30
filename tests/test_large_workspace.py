"""Regression tests for operations whose cost used to grow with every unrelated file."""

from __future__ import annotations

import json
import unittest
from dataclasses import replace
from unittest.mock import patch

from sqlalchemy import inspect

from iruka_vfs import constants
from iruka_vfs.limits import WorkspaceLimitError
from iruka_vfs.sqlalchemy_models import VFSFileNode
from tests import test_workspace_converged_api as _converged
from tests.support import DummyVirtualFileNode, without_background_checkpoints


class IncrementalIndexTest(_converged.ConvergedApiTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(without_background_checkpoints(self.SessionLocal))
        self.db = self.enterContext(self.SessionLocal())

    def _mirror(self, handle):
        store = self.service_state.get_workspace_state_store()
        return store.get_workspace_mirror(handle.workspace_id, tenant_key=handle.tenant_id)

    def _check_against_full_rebuild(self, handle) -> None:
        from iruka_vfs.mirror.indexing import rebuild_workspace_mirror_indexes_locked

        live = self._mirror(handle)
        rebuilt = replace(live)
        rebuild_workspace_mirror_indexes_locked(rebuilt)
        self.assertEqual(live.path_to_id, rebuilt.path_to_id)
        self.assertEqual(live.children_by_parent, rebuilt.children_by_parent)
        self.assertEqual(live.content_bytes, rebuilt.content_bytes)

    def test_moves_and_one_node_checkpoints_keep_indexes_in_sync(self) -> None:
        from iruka_vfs.mirror import checkpoint

        handle = self._handle(1900, {"a/sub/file": "文", "a/sub/empty": "", "a2/foo": "2", "b/bar": "1"})
        handle.bootstrap_snapshot(self.db, include_tree=False)
        self.enterContext(patch.object(checkpoint, "MEMORY_CACHE_FLUSH_BATCH", 1))
        for command in (
            "mkdir -p b/new/a && touch b/new/n b/new/a/f",
            "mv a b/old && mv b/old/sub b/new/sub",
            "mv b/new/a/f b/new/z && mv b/new/z b/new/alpha",
            "cd b/new && cat ./sub/../sub/file && mv sub renamed && cd ../..",
            "rm b/new/alpha && rm -r b/old && rm -r b/new/a b/new/n",
        ):
            with self.subTest(command=command):
                result = handle.bash(self.db, command, guidance="compact")
                self.assertEqual(result["exit_code"], 0, result["stderr"])
                self._check_against_full_rebuild(handle)
                self.assertTrue(handle.flush())
                self._check_against_full_rebuild(handle)
        handle.refresh(self.db, include_tree=False)
        self.assertEqual(handle.read_directory(self.db, "."), {
            "/workspace/a2/foo": "2",
            "/workspace/b/bar": "1",
            "/workspace/b/new/renamed/file": "文",
            "/workspace/b/new/renamed/empty": "",
        })

    def test_quota_tracks_truncation_restoration_removal_and_rejected_growth(self) -> None:
        handle = self._handle(1901, {"d/x": "文", "d/y": "y"})
        with patch.object(constants, "VFS_MAX_WORKSPACE_BYTES", 8):
            handle.ensure(self.db, include_tree=False)
            handle.write(self.db, "d/z", "😀")
            with self.assertRaises(WorkspaceLimitError):
                handle.write(self.db, "d/overflow", "!")
            handle.write(self.db, "d/z", "")
            handle.append(self.db, "d/y", "++")
            with self.assertRaises(WorkspaceLimitError):
                handle.restore(self.db, "d/z", 1)
            self._check_against_full_rebuild(handle)
            self.assertEqual(handle.bash(self.db, "rm d/x")["exit_code"], 0)
            handle.restore(self.db, "d/z", 1)
            self.assertTrue(handle.flush())
            self._check_against_full_rebuild(handle)
            self.assertEqual(self._mirror(handle).content_bytes, 7)
            # Turning off the cap must never leave a stale lower count.
            with patch.object(constants, "VFS_MAX_WORKSPACE_BYTES", 0):
                handle.append(self.db, "d/y", "!")
            with self.assertRaises(WorkspaceLimitError):
                handle.append(self.db, "d/y", "!")
            self._check_against_full_rebuild(handle)

    def test_point_operations_do_not_scan_or_sort_the_entire_directory(self) -> None:
        class Nodes(dict):
            def values(self):
                raise AssertionError("all nodes visited for a point operation")

        class Siblings(list):
            def __iter__(self):
                raise AssertionError("all siblings visited for a point operation")

            def sort(self, **kwargs):
                raise AssertionError("all siblings sorted for a point operation")

        handle = self._handle(1902, {f"wide/f{i:03d}": "ok" for i in range(100)})
        handle.bootstrap_snapshot(self.db, include_tree=False)
        mirror = self._mirror(handle)
        wide = mirror.path_to_id["/workspace/wide"]
        # Count algorithmic work, not wall time on a particular CI worker.
        mirror.nodes = Nodes(mirror.nodes)
        mirror.children_by_parent[wide] = Siblings(mirror.children_by_parent[wide])
        try:
            handle.append(self.db, "wide/f099", "!")
            handle.write(self.db, "wide/new", "text")
            result = handle.bash(self.db, "mv wide/new wide/a && rm wide/a && cat wide/f099", guidance="compact")
            self.assertEqual(result["exit_code"], 0, result["stderr"])
            self.assertTrue(result["stdout"].endswith("ok!"))
        finally:
            mirror.nodes = dict(mirror.nodes)
            mirror.children_by_parent[wide] = mirror.children_by_parent[wide][:]
        self._check_against_full_rebuild(handle)

    def test_repository_index_handles_swaps_replacements_and_purge(self) -> None:
        repo = self.dependency_resolution.resolve_vfs_repositories().node
        handle = self._handle(1903, {"a": "one", "b": "two", "c": "three"})
        handle.ensure(self.db, include_tree=False)
        result = handle.bash(self.db, "mv a swap && mv b a && mv swap b && rm c && echo new > c")
        self.assertEqual(result["exit_code"], 0, result["stderr"])
        self.assertTrue(handle.flush())
        home = self._mirror(handle).path_to_id["/workspace"]
        with patch.object(repo.state, "all_nodes", side_effect=AssertionError("scanned every workspace")):
            self.assertIsNotNone(repo.get_root(None, 1903, "test-tenant"))
            for name, content in {"a": "two", "b": "one", "c": "new\n"}.items():
                row = repo.get_child(
                    None, tenant_key="test-tenant", workspace_id=1903, parent_id=home, name=name, node_type="file",
                )
                self.assertEqual(row.content_text, content)
        handle.close(self.db)
        self.assertFalse(any(key[:2] == ("test-tenant", 1903) for key in repo.state.nodes_by_path))

    def test_in_memory_subtree_search_handles_deep_directories(self) -> None:
        repo = self.dependency_resolution.resolve_vfs_repositories().node
        parent = None
        for depth in range(1100):
            node = repo.create_node(
                None, tenant_key="test-tenant", workspace_id=1904, parent_id=parent,
                name="" if depth == 0 else "d", node_type="dir", content_text="", version_no=1,
            )
            if depth == 0:
                root = node.id
            parent = node.id
        file = repo.create_node(
            None, tenant_key="test-tenant", workspace_id=1904, parent_id=parent,
            name="x", node_type="file", content_text="needle", version_no=1,
        )
        matches = repo.search_subtree_files(
            None, workspace_id=1904, tenant_key="test-tenant", root_id=root, pattern="needle",
            use_case_insensitive=False, use_literal_case_sensitive=True,
        )
        self.assertEqual(matches, [{"id": file.id, "rel_path": "d/" * 1099 + "x", "content_text": "needle"}])


class RedisNodeDecodeTest(unittest.TestCase):
    def test_split_snapshots_decode_only_accessed_nodes_and_never_share_them(self) -> None:
        from iruka_vfs import workspace_state_serialization as codec

        meta = json.dumps(dict(workspace_id=1, root_id=1, tenant_key="t", session_id=1,
                               cwd_node_id=1, scope_key="s", requires_node_delta=True))
        rows = {
            1: dict(id=1, workspace_id=1, node_type="dir"),
            2: dict(id=2, workspace_id=1, parent_id=1, name="a", content_text="base"),
            3: dict(id=3, workspace_id=1, parent_id=1, name="b", content_text="untouched"),
        }
        split = dict(raw_nodes_value=json.dumps(rows),
                     raw_dirty_nodes_value=json.dumps({2: dict(rows[2], content_text="delta")}))
        with (
            patch.object(codec, "_virtual_file_node_model", return_value=VFSFileNode),
            patch.object(codec, "_decode_node", wraps=codec._decode_node) as decode,
        ):
            snapshot = codec.deserialize_workspace_mirror(meta, **split)
            self.assertEqual(len(snapshot.nodes), 3)
            self.assertIn(3, snapshot.nodes)
            decode.assert_not_called()
            self.assertEqual(snapshot.nodes[2].content_text, "delta")
            snapshot.nodes[2].content_text = "local"
            raw = json.loads(codec.serialize_workspace_nodes(snapshot.nodes))
            self.assertEqual(raw["2"]["content_text"], "local")
            self.assertEqual(raw["3"], rows[3])
            decode.assert_called_once()
            fresh = codec.deserialize_workspace_mirror(meta, **split)
            self.assertEqual(fresh.nodes[2].content_text, "delta")
            embedded = codec.deserialize_workspace_mirror(codec.serialize_workspace_mirror(snapshot))
            self.assertEqual(embedded.nodes[2].content_text, "local")
            self.assertFalse(embedded.requires_node_delta)

    def test_redis_outline_uses_one_snapshot_across_directories(self) -> None:
        from tests.test_hardening import RedisReadReuseTest

        harness = RedisReadReuseTest()
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        self.addCleanup(harness.tearDown)
        handle = harness._handle(1905, {f"d{i}/nested/file": "content" for i in range(30)})
        with harness.SessionLocal() as db:
            handle.bootstrap_snapshot(db, include_tree=False)
            reads = harness._count_mirror_reads()
            tree = handle.ensure(db)["tree"]
            self.assertEqual(tree.count("nested/"), 30)
            self.assertEqual(len(reads), 1)
            handle.close(db)

    def test_deep_outline_and_file_tree_keep_order_without_recursion(self) -> None:
        from iruka_vfs.mirror import serialization
        from iruka_vfs.models import WorkspaceMirror
        from iruka_vfs.service_ops.file_api import _build_file_tree_from_mirror
        from iruka_vfs.tree_view import render_virtual_tree

        mirror = WorkspaceMirror(
            tenant_key="t", scope_key="s", workspace_id=1, root_id=1, session_id=1, cwd_node_id=2,
            nodes={}, path_to_id={}, children_by_parent={}, workspace_metadata={},
        )
        for key in range(1, 1101):
            mirror.nodes[key] = DummyVirtualFileNode(
                id=key, parent_id=key - 1 if key > 1 else None, name="d", node_type="dir"
            )
            mirror.children_by_parent[key] = [key + 1]
        mirror.nodes[1101] = DummyVirtualFileNode(id=1101, parent_id=1100, name="end")
        with patch.object(serialization, "get_workspace_mirror", return_value=mirror):
            self.assertEqual(render_virtual_tree(None, 1, max_depth=2), "/\n└── d/\n    └── d/")
            self.assertIn("outline limited to 2 entries", render_virtual_tree(None, 1, max_entries=2))
            self.assertTrue(render_virtual_tree(None, 1).endswith("└── end"))
        tree = _build_file_tree_from_mirror(mirror, 2, "/d")
        for _ in range(1099):
            tree = tree["children"][0]
        self.assertEqual(tree["path"], "/d" * 1099 + "/end")

    def test_only_builtin_nodes_skip_per_attribute_history_on_load(self) -> None:
        from iruka_vfs import workspace_state_serialization as codec

        raw = json.dumps({"7": {
            "id": "7", "tenant_id": "t", "workspace_id": "3", "parent_id": "5", "name": "f",
            "content_text": "hello", "version_no": "2", "_sa_instance_state": "ignore", "unknown": "ignore",
        }})
        with patch.object(codec, "_virtual_file_node_model", return_value=VFSFileNode):
            node = codec.deserialize_workspace_nodes(raw)[7]
            self.assertIs(type(node), VFSFileNode)
            self.assertTrue(inspect(node).transient)
            self.assertEqual((node.workspace_id, node.id, node.parent_id, node.version_no), (3, 7, 5, 2))
            self.assertNotIn("unknown", vars(node))
            node.content_text = "after"
            self.assertTrue(inspect(node).attrs.content_text.history.has_changes())
            self.assertEqual(codec.deserialize_workspace_nodes(codec.serialize_workspace_nodes({7: node}))[7].content_text, "after")

        class CustomNode(DummyVirtualFileNode):
            def __init__(self, *, content_text, **fields):
                super().__init__(content_text=content_text.upper(), **fields)

        with patch.object(codec, "_virtual_file_node_model", return_value=CustomNode):
            node = codec.deserialize_workspace_nodes(raw)[7]
            self.assertIs(type(node), CustomNode)
            self.assertEqual(node.content_text, "HELLO")
