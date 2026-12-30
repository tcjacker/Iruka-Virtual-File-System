"""Large Redis mirrors with independent readers, interrupted writes and cache eviction."""
from __future__ import annotations

import base64
import json
import unittest
import zlib
from unittest.mock import patch

from iruka_vfs import constants, workspace_state_store
from iruka_vfs.errors import IncompleteWorkspaceSnapshot
from iruka_vfs.mirror import keys, shards
from iruka_vfs.mirror.mutation import WorkspaceLockLostError
from iruka_vfs.workspace_state_serialization import deserialize_workspace_mirror, serialize_workspace_mirror
from tests import test_hardening, test_redis_integration
from tests.support import InMemoryRedis


class _HashRedis(InMemoryRedis):
    def hkeys(self, key):
        return list(self.store.get(key, {}))

    def hget(self, key, field):
        return self.store.get(key, {}).get(field)

    def hmget(self, key, fields):
        return [self.hget(key, field) for field in fields]

    def hgetall(self, key):
        return self.store.get(key, {}).copy()

    def hset(self, key, *, mapping):
        self.store.setdefault(key, {}).update(mapping)

    def hdel(self, key, *fields):
        for field in fields:
            self.store[key].pop(field, None)


class RedisShardsTest(unittest.TestCase):
    def setUp(self):
        harness = self.harness = test_hardening.RedisReadReuseTest()
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        self.addCleanup(harness.tearDown)
        self.enterContext(patch.object(constants, "VFS_REDIS_SHARD_MIN_NODES", 4))
        self.client = _HashRedis()
        self.store = harness.service_state.get_workspace_state_store()
        self.enterContext(patch.object(self.store, "_redis_client_factory", lambda: self.client))
        self.db = self.enterContext(harness.SessionLocal())
        self.work = harness._handle(2310, {f"wide/f{i:03}": f"value {i}" for i in range(300)})
        self.work.bootstrap_snapshot(self.db, include_tree=False)
        self.ref = self.store.peek_workspace(2310, tenant_key="test-tenant").ref
        self.base = self.store._base_key(self.ref)
        self.key = keys.workspace_mirror_shards_key(self.base)
        self.meta = keys.workspace_mirror_key(self.base)

    def _reader(self):
        return workspace_state_store.RedisWorkspaceStateStore(redis_client_factory=lambda: self.client)

    def test_cold_point_read_and_first_edit_decode_only_touched_buckets(self):
        self.store._shards.forget(self.key)
        with patch.object(shards, "_decode_field", wraps=shards._decode_field) as decode:
            self.assertEqual(self.work.read_file(self.db, "wide/f299"), "value 299")
            self.work.append(self.db, "wide/f299", "!")
            self.assertEqual(self.work.read_file(self.db, "wide/f299"), "value 299!")
            self.assertTrue(self.work.flush())
        decoded = [call.args[0] for call in decode.call_args_list]
        self.assertLess(len(decoded), 12, decoded)
        self.assertEqual(len(set(decoded)), len(decoded))
        self.assertGreater(len(self.client.hkeys(self.key)), 200)

    def test_cold_snapshot_can_finish_after_hash_replacement_and_local_eviction(self):
        reader = self._reader()
        old = reader.load_workspace_mirror(self.ref)
        self.assertEqual(len(old.nodes), 303)
        self.assertEqual(len(old.path_to_id), 303)
        reader._shards.forget(self.key)
        self.work.append(self.db, "wide/f299", "!")
        self.assertEqual(self.work.bash(self.db, "mv wide newer")["exit_code"], 0)
        with patch.object(self.client, "hmget", side_effect=AssertionError("late Redis fetch")):
            node_id = old.path_to_id["/workspace/wide/f299"]
            self.assertEqual(old.nodes[node_id].content_text, "value 299")
            self.assertEqual(len(old.children_by_parent[old.nodes[node_id].parent_id]), 300)
            self.assertNotIn("/workspace/newer", old.path_to_id)

    def test_cold_reader_detects_corrupt_payload_even_in_an_untouched_bucket(self):
        field = next(
            name for name, raw in self.client.hgetall(self.key).items()
            if name.startswith("p") and "wide" in raw
        )
        raw = self.client.hget(self.key, field)
        self.client.hset(self.key, mapping={field: raw.replace("wide", "gone")})
        with self.assertRaisesRegex(IncompleteWorkspaceSnapshot, "checksum"):
            self._reader().load_workspace_mirror(self.ref)

    def test_invalid_manifest_never_exposes_an_incomplete_snapshot(self):
        original = json.loads(self.client.get(self.meta))
        for manifest in (None, {}, [None], ["unknown:version"], original["shards_v1"] * 2):
            payload = {**original, "shards_v1": manifest}
            self.client.set(self.meta, json.dumps(payload))
            with self.assertRaisesRegex(IncompleteWorkspaceSnapshot, "manifest"):
                self._reader().load_workspace_mirror(self.ref)

    def test_mixed_legacy_and_checksummed_fields_support_incremental_writes(self):
        path = "/workspace/wide/f299"
        node_id = self.store.load_workspace_mirror(self.ref).path_to_id[path]
        field = next(name for name in self.client.hkeys(self.key) if name.startswith(f"n{node_id % 128}:"))
        legacy = ":".join(field.split(":")[:2])
        metadata = json.loads(self.client.get(self.meta))
        names = metadata["shards_v1"]
        names[names.index(field)] = legacy
        self.client.set(self.meta, json.dumps(metadata))
        self.client.hset(self.key, mapping={legacy: self.client.hget(self.key, field)})
        self.client.hdel(self.key, field)
        self.work.append(self.db, path, "+updated")
        self.assertNotIn(legacy, self.client.hkeys(self.key))
        self.assertEqual(self._reader().load_workspace_mirror(self.ref).nodes[node_id].content_text, "value 299+updated")

    def test_compressed_utf8_bucket_is_charged_at_its_original_size(self):
        text = "景色🌳" * 4000
        self.work.write(self.db, "wide/f299", text)
        self.assertTrue(self.work.flush())
        reader = self._reader()
        mirror = reader.load_workspace_mirror(self.ref)
        node_id = mirror.path_to_id["/workspace/wide/f299"]
        field = next(name for name in self.client.hkeys(self.key) if name.startswith(f"n{node_id % 128}:"))
        packed = self.client.hget(self.key, field)
        self.assertTrue(packed.startswith("z:"))
        self.assertTrue(packed.isascii())
        size = reader._shards._cache[self.key, field][1]
        self.assertGreaterEqual(size, len(text.encode("utf-8")))
        self.assertGreater(size, len(packed))
        self.assertEqual(mirror.nodes[node_id].content_text, text)

    def test_compression_rejects_excess_output_trailing_bytes_and_truncation(self):
        data = zlib.compress(b" " * 8192)
        for expected, packed in (
            (shards._MAX_PACKED_BYTES + 1, data),
            (2048, data),
            (8192, data + data),
            (8192, data[:-1]),
        ):
            with self.subTest(expected=expected, length=len(packed)):
                raw = f"z:{expected}:" + base64.b64encode(packed).decode("ascii")
                with self.assertRaises(IncompleteWorkspaceSnapshot):
                    shards._inflate(raw)

    def test_point_writes_replace_one_field_and_other_readers_fetch_only_that_field(self):
        reader = self._reader()
        before = set(self.client.hkeys(self.key))
        metadata = json.loads(self.client.get(self.meta))
        self.assertEqual(before, set(metadata["shards_v1"]))
        self.assertNotIn("path_to_id", metadata)
        self.assertNotIn("virtual_workspace_files", metadata["workspace_metadata"])
        self.assertIsNone(self.client.get(keys.workspace_mirror_nodes_key(self.base)))
        first = reader.load_workspace_mirror(self.ref)
        path = "/workspace/wide/f299"
        node_id = first.path_to_id[path]
        with patch.object(self.client, "hmget", wraps=self.client.hmget) as fetch:
            reader.load_workspace_mirror(self.ref)
            fetch.assert_not_called()
            self.work.append(self.db, path, "新")
            changed = {name for name in self.client.hkeys(self.key) if name not in before and not name.startswith("v:")}
            self.assertEqual(len(changed), 1)
            second = reader.load_workspace_mirror(self.ref)
            fetch.assert_called_once_with(self.key, list(changed))
        self.assertEqual(first.nodes[node_id].content_text, "value 299")
        self.assertEqual(second.nodes[node_id].content_text, "value 299新")
        self.assertTrue(self.work.flush())
        self.assertEqual(set(self.client.hkeys(self.key)), set(json.loads(self.client.get(self.meta))["shards_v1"]))

    def test_cache_never_shares_mutable_values_across_reads(self):
        mirror = self.store.load_workspace_mirror(self.ref)
        copy = deserialize_workspace_mirror(serialize_workspace_mirror(mirror))
        node_id = mirror.path_to_id["/workspace/wide/f000"]
        parent = mirror.nodes[node_id].parent_id
        mirror.nodes[node_id].content_text = "unpublished"
        mirror.children_by_parent[parent].clear()
        mirror.path_to_id.clear()
        mirror.workspace_metadata["virtual_workspace_files"].clear()
        state = self.store.peek_workspace(2310, tenant_key="test-tenant")
        state.workspace_metadata["virtual_workspace_files"].pop()
        other = self.store.load_workspace_mirror(self.ref)
        self.assertEqual(other.nodes[node_id].content_text, "value 0")
        self.assertEqual(dict(other.path_to_id), copy.path_to_id)
        self.assertEqual(other.children_by_parent[parent], copy.children_by_parent[parent])
        self.assertEqual(other.workspace_metadata, copy.workspace_metadata)

    def test_temp_subtree_remap_then_move_and_unlink_survive_cold_reads(self):
        self.work.write(self.db, "draft/nested/file", "one")
        self.work.append(self.db, "draft/nested/file", "+two")
        with patch.object(self.harness.checkpoint, "MEMORY_CACHE_FLUSH_BATCH", 1):
            self.assertTrue(self.work.flush())
        result = self.work.bash(self.db, "mv draft moved && rm wide/f100")
        self.assertEqual(result["exit_code"], 0, result["stderr"])
        self.assertTrue(self.work.flush())
        cold = self._reader().load_workspace_mirror(self.ref)
        self.assertNotIn("/workspace/draft/nested/file", cold.path_to_id)
        self.assertNotIn("/workspace/wide/f100", cold.path_to_id)
        self.assertTrue(all(key > 0 for key in cold.nodes))
        self.assertEqual(set(cold.nodes), set(cold.path_to_id.values()))
        self.assertEqual(sorted(cold.nodes), sorted(i for group in cold.children_by_parent.values() for i in group))
        self.work.refresh(self.db, include_tree=False)
        self.assertEqual(self.work.read_file(self.db, "moved/nested/file"), "one+two")
        self.assertEqual(len(self.work.read_directory(self.db, "wide")), 299)

    def test_changing_the_format_on_a_live_mirror_preserves_the_files(self):
        self.work.append(self.db, "wide/f000", "A")
        old = self._reader().load_workspace_mirror(self.ref)
        with patch.object(constants, "VFS_REDIS_SHARD_MIN_NODES", 0):
            self.work.append(self.db, "wide/f000", "B")
            self.assertIsNone(self.client.get(self.key))
            self.assertTrue(self.client.get(keys.workspace_mirror_nodes_key(self.base)))
            with self.assertRaises(WorkspaceLockLostError):
                self.store.set_workspace_mirror(old)
            self.work.append(self.db, "wide/f000", "C")
        self.work.append(self.db, "wide/f000", "D")
        self.assertTrue(self.client.hkeys(self.key))
        self.assertIsNone(self.client.get(keys.workspace_mirror_dirty_nodes_key(self.base)))
        self.assertTrue(self.work.flush())
        self.assertEqual(self.work.read_file(self.db, "wide/f000"), "value 0ABCD")

    def test_missing_or_incorrect_derived_index_cannot_hide_a_scoped_dirty_workspace(self):
        index = keys.workspace_index_key(self.ref.tenant_key, self.ref.workspace_id, self.ref.scope_key)
        for incorrect in (False, True):
            with self.subTest(incorrect=incorrect):
                self.work.append(self.db, "wide/f000", "X")
                if incorrect:
                    self.client.set(index, "another-workspace")
                else:
                    self.client.delete(index)
                expected = "value 0XX" if incorrect else "value 0X"
                self.assertEqual(self.work.read_file(self.db, "wide/f000"), expected)
                self.assertTrue(self.work.flush())
                self.work.refresh(self.db, include_tree=False)
                self.assertEqual(self.work.read_file(self.db, "wide/f000"), expected)
                self.assertNotIn("another-workspace:lock", self.client.locks)

    def test_generation_changes_on_metadata_only_saves_and_deletions(self):
        reader = self._reader()
        for command in ("cd wide", "rm /workspace/wide/f000"):
            with self.subTest(command=command):
                previous = reader.load_workspace_mirror(self.ref)
                result = self.work.bash(self.db, command, guidance="compact")
                self.assertEqual(result["exit_code"], 0, result["stderr"])
                with self.assertRaises(WorkspaceLockLostError):
                    reader.set_workspace_mirror(previous)
                self.assertTrue(self.work.flush())
                with self.assertRaises(WorkspaceLockLostError):
                    reader.set_workspace_mirror(previous)
        mirror = reader.load_workspace_mirror(self.ref)
        self.assertEqual(mirror.cwd_node_id, mirror.path_to_id["/workspace/wide"])
        self.assertNotIn("/workspace/wide/f000", mirror.path_to_id)

    def test_readers_retry_a_generation_change_without_mixing_two_versions(self):
        reader = self._reader()
        old = reader.load_workspace_mirror(self.ref)
        read = self.client.mget
        changed = False

        def interleave(names):
            nonlocal changed
            data = read(names)
            if not changed:
                changed = True
                self.work.append(self.db, "wide/f001", "B")
            return data

        with patch.object(self.client, "mget", interleave):
            fresh = reader.load_workspace_mirror(self.ref)
        self.assertGreater(fresh.revision, old.revision)
        self.assertEqual(fresh.nodes[fresh.path_to_id["/workspace/wide/f001"]].content_text, "value 1B")
        with self.assertRaises(WorkspaceLockLostError):
            reader.set_workspace_mirror(old)

    def test_cached_reader_rejects_a_missing_or_replaced_shard_even_at_same_size(self):
        old = self.client.hkeys(self.key)[0]
        before = self.client.hget(self.key, old)
        self.client.hdel(self.key, old)
        with self.assertRaises(IncompleteWorkspaceSnapshot):
            self.store.load_workspace_mirror(self.ref)
        self.client.hset(self.key, mapping={old + "other": before})
        with self.assertRaises(IncompleteWorkspaceSnapshot):
            self.store.load_workspace_mirror(self.ref)

    def test_cache_budget_and_disabled_cache_do_not_change_results(self):
        for limit in (0, 1000):
            with self.subTest(limit=limit), patch.object(constants, "VFS_REDIS_SHARD_CACHE_BYTES", limit):
                reader = self._reader()
                for _ in range(2):
                    mirror = reader.load_workspace_mirror(self.ref)
                    self.assertEqual(mirror.nodes[mirror.path_to_id["/workspace/wide/f001"]].content_text, "value 1")
                    self.assertLessEqual(reader._shards._bytes, limit)


class ShardedCheckpointTest(unittest.TestCase):
    def test_lost_sql_confirmation_and_later_rename_keep_the_original_row(self):
        from tests import test_checkpoint_recovery

        self.enterContext(patch.object(constants, "VFS_REDIS_SHARD_MIN_NODES", 1))
        harness = test_checkpoint_recovery.RecoverCheckpointTest()
        with patch.object(test_checkpoint_recovery, "InMemoryRedis", _HashRedis):
            harness.setUp()
        self.addCleanup(harness.doCleanups)
        work, db = harness.work, harness.db
        work.write(db, "notes/sub/new", "one")
        self.assertTrue(harness._lose_confirmation())
        self.assertEqual(harness._stored()["new"], "one")
        harness._command("mv notes drafts")
        work.append(db, "drafts/sub/new", "+two")
        self.assertTrue(work.flush())
        work.refresh(db, include_tree=False)
        self.assertEqual(work.read_file(db, "drafts/sub/new"), "one+two")
        self.assertEqual(work.read_directory(db, "."), {
            "/workspace/files/demo.txt": "seed", "/workspace/drafts/sub/new": "one+two",
        })


@unittest.skipUnless(test_redis_integration.TEST_REDIS_URL, "VFS_TEST_REDIS_URL is not set")
class RedisShardIntegrationTest(unittest.TestCase):
    def setUp(self):
        from iruka_vfs.service_ops.state import get_workspace_state_store

        harness = test_redis_integration.RedisIntegrationTest()
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        self.addCleanup(harness.tearDown)
        self.enterContext(patch.object(constants, "VFS_REDIS_SHARD_MIN_NODES", 2))
        self.enterContext(harness._without_background_checkpoints())
        self.client = harness.client
        self.db = self.enterContext(harness.SessionLocal())
        self.work = harness._workspace(2311)
        self.work.ensure(self.db, include_tree=False)
        self.store = get_workspace_state_store()
        self.ref = self.store.peek_workspace(2311, tenant_key="test-tenant").ref
        base = self.store._base_key(self.ref)
        self.key = keys.workspace_mirror_shards_key(base)
        self.lock = keys.workspace_lock_key(base)

    def test_expiring_hash_during_a_write_is_replaced_atomically_and_follows_ttl(self):
        self.assertGreater(self.client.ttl(self.key), 0)
        encode = workspace_state_store.serialize_workspace_mirror_meta
        first = True

        def expire(*args, **kwargs):
            nonlocal first
            if first:
                first = False
                self.assertTrue(self.client.pexpire(self.key, 0))
            return encode(*args, **kwargs)

        with patch.object(workspace_state_store, "serialize_workspace_mirror_meta", expire):
            self.work.append(self.db, "files/demo.txt", "latest")
        self.assertEqual(self.client.ttl(self.key), -1)
        self.assertTrue(self.work.flush())
        self.assertGreater(self.client.ttl(self.key), 0)
        self.assertEqual(self.work.read_file(self.db, "files/demo.txt"), "line1\nline2\nlatest")
        self.work.close(self.db)
        self.assertFalse(self.client.exists(self.key))

    def test_cold_reader_keeps_compressed_content_through_a_later_plain_write(self):
        path = "/workspace/files/demo.txt"
        before = "第一次提交🌍" * 2400
        self.work.write(self.db, path, before)
        self.assertTrue(self.work.flush())
        reader = workspace_state_store.RedisWorkspaceStateStore(redis_client_factory=lambda: self.client)
        old = reader.load_workspace_mirror(self.ref)
        self.assertTrue(any(raw.startswith("z:") for raw in self.client.hvals(self.key)))
        self.work.write(self.db, path, "new")
        self.assertTrue(self.work.flush())
        self.assertFalse(any(raw.startswith("z:") for raw in self.client.hvals(self.key)))
        new = reader.load_workspace_mirror(self.ref)
        self.assertEqual(old.nodes[old.path_to_id[path]].content_text, before)
        self.assertEqual(new.nodes[new.path_to_id[path]].content_text, "new")
        self.work.close(self.db)

    def test_losing_the_lock_after_encoding_cannot_replace_a_shard_or_poison_the_cache(self):
        before = self.client.hgetall(self.key)
        encode = workspace_state_store.serialize_workspace_mirror_meta

        def lose(*args, **kwargs):
            raw = encode(*args, **kwargs)
            self.client.set(self.lock, "new-owner", px=10_000)
            return raw

        with patch.object(workspace_state_store, "serialize_workspace_mirror_meta", lose):
            with self.assertRaises(WorkspaceLockLostError):
                self.work.append(self.db, "files/demo.txt", "never")
        self.assertEqual(self.client.hgetall(self.key), before)
        self.client.delete(self.lock)
        self.assertEqual(self.work.read_file(self.db, "files/demo.txt"), "line1\nline2\n")
        self.work.close(self.db)
