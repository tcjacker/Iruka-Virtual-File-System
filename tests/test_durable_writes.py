"""Synchronous writes with real SQLite transactions and a fault-injected mirror."""
from __future__ import annotations

import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import patch

from sqlalchemy import create_engine, event, select, update
from sqlalchemy.orm import Session

from iruka_vfs import (
    WorkspaceDurabilityError,
    build_workspace_seed,
    build_profile_persistent_dependencies,
    configure_vfs_dependencies,
    create_workspace,
)
from iruka_vfs.dependencies import get_vfs_dependencies
from iruka_vfs.dependency_resolution import resolve_vfs_repositories
from iruka_vfs.mirror import checkpoint, keys
from iruka_vfs.mirror.serialization import workspace_read_snapshot
from iruka_vfs.sqlalchemy_models import VFSFileNode, VFSShellSession, VFSWorkspace
from iruka_vfs.workspace_state_store import RedisWorkspaceStateStore
from iruka_vfs.workspace_state_serialization import serialize_workspace_nodes
from tests import test_hardening
from tests.support import InMemoryRedis


class DurableWorkspaceHarness(unittest.TestCase):
    def setUp(self):
        from iruka_vfs.integrations.agent import shell

        self.harness = test_hardening.TwoDatabasesTest()
        self.harness.setUp()
        self.addCleanup(self.harness.doCleanups)
        self.addCleanup(self.harness.tearDown)
        self.client = InMemoryRedis()
        self.store = RedisWorkspaceStateStore(redis_client_factory=lambda: self.client)
        self.config = build_profile_persistent_dependencies(
            settings=get_vfs_dependencies().settings,
            workspace_state_store=self.store,
            repository_backend="sqlalchemy",
            durability="sync",
        )
        configure_vfs_dependencies(self.config)
        self.enterContext(patch.object(shell, "ensure_async_log_worker"))
        self.enterContext(patch.object(shell, "enqueue_virtual_command_log"))
        self.db = self.enterContext(self.harness.SessionLocal())
        self.work = self.harness._workspace(self.db, 912, "seed")
        self.ref = self.store.peek_workspace(912, tenant_key="test-tenant").ref

    def _stored(self):
        with self.harness.SessionLocal() as db:
            return self.harness._files(db, 912)

    def _assert_clean(self):
        mirror = self.store.load_workspace_mirror(self.ref)
        self.assertFalse(checkpoint.mirror_has_dirty_state(mirror))
        self.assertFalse(any(key < 0 for key in mirror.nodes))
        self.assertIsNone(self.store.get_checkpoint_due_at(self.ref))
        self.assertEqual(self.store.get_dirty_workspace_count(), 0)
        with self.harness.SessionLocal() as db:
            receipt = db.get(VFSShellSession, mirror.session_id).env_json["_iruka_checkpoint_v1"]
            self.assertEqual(receipt["id"], mirror.committed_checkpoint_id)


class DurableWritesTest(DurableWorkspaceHarness):
    def test_host_api_commits_without_flush_and_never_leaves_temporary_ids(self):
        self.work.write(self.db, "a/b/c", "one")
        self.assertEqual(self._stored()["c"], "one")
        self.work.append(self.db, "a/b/c", "文")
        self.work.edit(self.db, "a/b/c", "文", "two")
        self.assertEqual(self._stored()["c"], "onetwo")
        self.work.restore(self.db, "a/b/c", 1)
        self.assertEqual(self._stored()["c"], "one")
        with self.harness.SessionLocal() as db:
            self.assertEqual(db.scalar(select(VFSFileNode.version_no).filter_by(name="c")), 4)
        self._assert_clean()
        self.assertFalse(checkpoint.runtime_state.workspace_checkpoint_worker_started)

    def test_concurrent_handles_preserve_every_acknowledged_append(self):
        def append(worker):
            with self.harness.SessionLocal() as db:
                work = create_workspace(workspace=db.get(VFSWorkspace, 912), workspace_seed=self.work.runtime_seed)
                for i in range(8):
                    work.append(db, "transcript", f"{worker}/{i}\n")

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(append, range(4)))
        expected = [f"{worker}/{i}" for worker in range(4) for i in range(8)]
        self.assertCountEqual(self._stored()["transcript"].splitlines(), expected)
        self.client.store.clear()
        self.assertCountEqual(self.work.read_file(self.db, "transcript").splitlines(), expected)

    def test_agent_session_and_nonzero_exit_keep_completed_commands(self):
        with self.work.agent_session(self.db, guidance="compact") as shell:
            shell.run("echo one > note")
            self.assertEqual(self._stored()["note"], "one\n")
            result = shell.run("echo two >> note && false")
            self.assertNotEqual(result["exit_code"], 0)
            self.assertEqual(self._stored()["note"], "one\ntwo\n")

    def test_each_host_read_uses_the_copy_checked_against_sql(self):
        self.work.write(self.db, "note", "latest")
        for read in (
            lambda: self.work.read_file(self.db, "note"),
            lambda: self.work.read_directory(self.db, "."),
            lambda: self.work.file_tree(self.db),
            lambda: self.work.history(self.db, "note"),
        ):
            with patch.object(self.store, "_read_mirror_at", wraps=self.store._read_mirror_at) as load:
                read()
                self.assertEqual(load.call_count, 1)

    def test_one_shell_chain_one_transaction_events_see_the_final_committed_tree(self):
        commits, events = [], []
        self.addCleanup(self.work.on_change(lambda e: events.append((e["kind"], self._stored()))))
        def committed(conn):
            commits.append(1)
        event.listen(self.harness.engine, "commit", committed)
        self.addCleanup(event.remove, self.harness.engine, "commit", committed)
        with patch.object(checkpoint, "MEMORY_CACHE_FLUSH_BATCH", 1):
            result = self.work.bash(self.db, "mkdir -p a/b && cd a/b && echo text > temp && mv temp final")
        self.assertEqual(result["exit_code"], 0, result["stderr"])
        self.assertEqual(len(commits), 1)
        self.assertGreaterEqual(len(events), 3)
        self.assertTrue(all(files == {"demo.txt": "seed", "final": "text\n"} for _, files in events))
        self._assert_clean()
        self.client.store.clear()
        self.assertEqual(self.work.bash(self.db, "pwd")["stdout"], "/workspace/a/b")
        self.assertEqual(self.work.read_file(self.db, "a/b/final"), "text\n")

    def test_sql_failure_never_publishes_a_partial_tree_or_rolls_back_the_host(self):
        callbacks = []
        self.addCleanup(self.work.on_change(callbacks.append))
        before = dict(self.client.store)
        host_object = VFSWorkspace(tenant_id="test-tenant", runtime_key="host", metadata_json={})
        self.db.add(host_object)
        with patch.object(type(resolve_vfs_repositories().session), "save_checkpoint_receipt",
                          side_effect=RuntimeError("disk full")):
            with self.assertRaises(WorkspaceDurabilityError) as caught:
                self.work.bash(self.db, "mkdir drafts && echo text > drafts/new && rm files/demo.txt")
        self.assertIs(caught.exception.committed, False)
        self.assertIn(host_object, self.db.new)
        self.assertEqual(self.client.store, before)
        self.assertEqual(callbacks, [])
        self.assertEqual(getattr(self.client, "published", []), [])
        self.assertEqual(self._stored(), {"demo.txt": "seed"})
        self.assertEqual(self.work.read_directory(self.db, "."), {"/workspace/files/demo.txt": "seed"})

    def test_ambiguous_commit_repairs_warm_handle_without_repeating_append(self):
        commit = Session.commit
        def lost(session):
            commit(session)
            raise ConnectionError("commit reply lost")
        with patch.object(Session, "commit", lost):
            with self.assertRaises(WorkspaceDurabilityError) as caught:
                self.work.append(self.db, "files/demo.txt", "+once")
        self.assertIsNone(caught.exception.committed)
        self.assertEqual(self._stored()["demo.txt"], "seed+once")
        self.assertEqual(self.work.read_file(self.db, "files/demo.txt"), "seed+once")
        self.work.append(self.db, "files/demo.txt", "+next")
        self.assertEqual(self._stored()["demo.txt"], "seed+once+next")
        self._assert_clean()

    def test_redis_failure_after_commit_does_not_leak_the_staged_copy(self):
        with workspace_read_snapshot(912, tenant_key=self.ref.tenant_key, scope_key=self.ref.scope_key):
            with patch.object(self.store, "set_workspace_mirror", side_effect=ConnectionError("lost Redis")):
                with self.assertRaises(WorkspaceDurabilityError) as caught:
                    self.work.write(self.db, "a/sub/file", "saved")
            self.assertIs(caught.exception.committed, True)
            self.assertEqual(self._stored()["file"], "saved")
            self.assertEqual(self.work.read_file(self.db, "a/sub/file"), "saved")
        self._assert_clean()

    def test_result_failure_reports_a_committed_append(self):
        with patch("iruka_vfs.tree_view.render_virtual_tree", side_effect=ConnectionError("lost outline")):
            with self.assertRaises(WorkspaceDurabilityError) as caught:
                self.work.run(self.db, "echo once >> files/demo.txt")
        self.assertIs(caught.exception.committed, True)
        self.assertIsInstance(caught.exception.__cause__, ConnectionError)
        self.assertEqual(self._stored()["demo.txt"], "seedonce\n")
        self._assert_clean()

    def test_sync_scopes_do_not_probe_redis_after_a_completed_command(self):
        with patch.object(type(self.work), "flush", side_effect=AssertionError("redundant flush")):
            self.work.run(self.db, "echo one > note")
            with self.work.agent_session(self.db) as shell:
                shell.run("echo two >> note")
        self.assertEqual(self._stored()["note"], "one\ntwo\n")

    def test_restore_of_old_redis_backup_and_torn_snapshot_on_a_warm_handle(self):
        self.work.write(self.db, "a", "before")
        old = dict(self.client.store)
        self.work.write(self.db, "a", "after")
        self.client.store = old
        self.work.append(self.db, "a", "!")
        self.assertEqual(self._stored()["a"], "after!")
        self.client.delete(keys.workspace_mirror_nodes_key(self.store._base_key(self.ref)))
        self.assertEqual(self.work.read_file(self.db, "a"), "after!")
        self._assert_clean()

    def test_sql_fence_rejects_a_stale_writer_even_after_the_preflight(self):
        from iruka_vfs.mirror import durability

        original = durability._save_changes
        def interleave(db, mirror, ref):
            # Simulate loss of the Redis lease and a second writer committing.
            self.client.locks.clear()
            with patch.object(durability, "_save_changes", original):
                with ThreadPoolExecutor(max_workers=1) as pool:
                    def successor():
                        with self.harness.SessionLocal() as other:
                            self.work.append(other, "files/demo.txt", "+winner")
                    pool.submit(successor).result(timeout=5)
            original(db, mirror, ref)
        with patch.object(durability, "_save_changes", interleave):
            with self.assertRaises(WorkspaceDurabilityError) as caught:
                self.work.append(self.db, "files/demo.txt", "+stale")
        self.assertIs(caught.exception.committed, False)
        self.assertEqual(self._stored()["demo.txt"], "seed+winner")
        self._assert_clean()

    def test_refresh_fences_off_a_backup_from_before_an_external_change(self):
        self.work.write(self.db, "files/demo.txt", "before")
        old = dict(self.client.store)
        with self.harness.SessionLocal.begin() as other:
            other.execute(update(VFSFileNode).where(VFSFileNode.name == "demo.txt").values(
                content_text="external", version_no=40,
            ))
        self.work.refresh(self.db, include_tree=False)
        self.client.store = old
        result = self.work.append(self.db, "files/demo.txt", "+next")
        self.assertEqual(result["version"], 41)
        self.assertEqual(self._stored()["demo.txt"], "external+next")

    def test_bootstrap_fences_off_the_old_seed_manifest(self):
        old = dict(self.client.store)
        row = self.work.workspace
        self.work.close(self.db)
        seed = build_workspace_seed(
            runtime_key=row.runtime_key, tenant_id=row.tenant_id,
            workspace_files={"files/demo.txt": "seed", "files/extra.txt": "new"},
        )
        reopened = create_workspace(workspace=row, workspace_seed=seed)
        reopened.ensure(self.db, include_tree=False)
        self.client.store = old
        self.assertEqual(reopened.read_file(self.db, "files/extra.txt"), "new")
        self.assertEqual(reopened.bash(self.db, "mv files archive")["exit_code"], 0)
        self.client.store.clear()
        self.assertEqual(reopened.read_directory(self.db, "."), {
            "/workspace/archive/demo.txt": "seed", "/workspace/archive/extra.txt": "new",
        })

    def test_stale_node_key_with_a_current_receipt_cannot_overwrite_committed_data(self):
        self.work.write(self.db, "files/demo.txt", "old")
        key = keys.workspace_mirror_nodes_key(self.store._base_key(self.ref))
        old = self.client.get(key)
        self.work.write(self.db, "files/demo.txt", "new")
        self.client.set(key, old)
        result = self.work.append(self.db, "files/demo.txt", "+next")
        self.assertEqual(result["version"], 4)
        self.assertEqual(self._stored()["demo.txt"], "new+next")

    def test_old_content_delta_cannot_override_a_synchronous_commit(self):
        self.work.write(self.db, "files/demo.txt", "new")
        mirror = self.store.load_workspace_mirror(self.ref)
        node = mirror.nodes[mirror.path_to_id["/workspace/files/demo.txt"]]
        node.content_text = "old"
        key = keys.workspace_mirror_dirty_nodes_key(self.store._base_key(self.ref))
        self.client.set(key, serialize_workspace_nodes({node.id: node}))
        self.assertEqual(self.work.read_file(self.db, "files/demo.txt"), "new")
        self.assertIsNone(self.client.get(key))

    def test_sync_logging_never_commits_the_host_session(self):
        from iruka_vfs.integrations.agent import shell

        row = self.db.get(VFSWorkspace, 912)
        previous = row.status
        row.status = "pending"
        with patch.object(shell, "ASYNC_COMMAND_LOGGING", False):
            self.assertEqual(self.work.bash(self.db, "echo hi > log")["exit_code"], 0)
        self.assertIn(row, self.db.dirty)
        self.db.rollback()
        self.assertEqual(row.status, previous)
        self.assertEqual(self._stored()["log"], "hi\n")

    def test_sync_rejects_shared_connections_before_touching_a_host_transaction(self):
        from iruka_vfs.mirror.durability import check_engine
        from sqlalchemy.pool import StaticPool

        for engine in (create_engine("sqlite://"), create_engine("sqlite:///shared.db", poolclass=StaticPool)):
            self.addCleanup(engine.dispose)
            with self.assertRaisesRegex(WorkspaceDurabilityError, "independent connections"):
                check_engine(engine)

    def test_autocommit_connection_cannot_publish_a_partial_write(self):
        engine = self.harness.engine.execution_options(isolation_level="AUTOCOMMIT")
        before = dict(self.client.store)
        with Session(bind=engine) as db:
            with self.assertRaisesRegex(WorkspaceDurabilityError, "AUTOCOMMIT") as caught:
                self.work.append(db, "files/demo.txt", "+unsafe")
        self.assertIs(caught.exception.committed, False)
        self.assertEqual(self._stored(), {"demo.txt": "seed"})
        self.assertEqual(self.client.store, before)

    def test_mixed_writer_configuration_does_not_publish_a_background_delta(self):
        meta_key = keys.workspace_mirror_key(self.store._base_key(self.ref))
        value = json.loads(self.client.get(meta_key))
        value["dirty_session"] = True
        self.client.set(meta_key, json.dumps(value))
        with self.assertRaisesRegex(WorkspaceDurabilityError, "background"):
            self.work.write(self.db, "new", "new")
        self.assertFalse(self.work.flush(self.db))
        self.assertTrue(self.store.peek_workspace(912, tenant_key=self.ref.tenant_key).dirty)
        self.assertEqual(self._stored(), {"demo.txt": "seed"})

    def test_invalid_modes_fail_before_replacing_the_running_configuration(self):
        for override in (dict(durability="typo"), dict(repository_backend="memory"),
                         dict(workspace_state_backend="local-memory")):
            with self.subTest(override=override), self.assertRaises(ValueError):
                configure_vfs_dependencies(replace(self.config, **override))
            self.assertIs(get_vfs_dependencies(), self.config)
