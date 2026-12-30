from __future__ import annotations

import importlib
import os
import threading
import unittest
import uuid
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from iruka_vfs import build_workspace_seed, create_workspace
from iruka_vfs.dependencies import VFSDependencies, configure_vfs_dependencies
from iruka_vfs.sqlalchemy_models import Base, VFSFileNode, VFSShellCommand, VFSShellSession, VFSWorkspace

TEST_REDIS_URL = os.environ.get("VFS_TEST_REDIS_URL", "").strip()

_RELOADED_MODULES = [
    "iruka_vfs.dependency_resolution",
    "iruka_vfs.service_ops.state",
    "iruka_vfs.models",
    "iruka_vfs.pathing.resolution",
    "iruka_vfs.runtime.filesystem",
    "iruka_vfs.runtime.executor",
    "iruka_vfs.runtime.fs_commands",
    "iruka_vfs.runtime.search",
    "iruka_vfs.runtime",
    "iruka_vfs.integrations.agent.shell",
    "iruka_vfs.service_ops.bootstrap",
    "iruka_vfs.service_ops.access_mode",
    "iruka_vfs.service_ops.file_api",
    "iruka_vfs.workspace_mirror",
    "iruka_vfs.mirror.checkpoint",
    "iruka_vfs.service",
]


@unittest.skipUnless(TEST_REDIS_URL, "VFS_TEST_REDIS_URL is not set")
class RedisIntegrationTest(unittest.TestCase):
    """Runs the ephemeral-redis profile against a real Redis server."""

    def setUp(self) -> None:
        import redis

        from iruka_vfs import runtime_state

        self.namespace = f"itest-{uuid.uuid4().hex[:12]}"
        configure_vfs_dependencies(
            VFSDependencies(
                settings=SimpleNamespace(
                    default_tenant_id="test-tenant",
                    redis_key_namespace=self.namespace,
                    redis_url=TEST_REDIS_URL,
                    database_url="sqlite://",
                ),
                AgentWorkspace=VFSWorkspace,
                VirtualFileNode=VFSFileNode,
                VirtualShellCommand=VFSShellCommand,
                VirtualShellSession=VFSShellSession,
                load_project_state_payload=lambda *args, **kwargs: {},
                runtime_profile="ephemeral-redis",
            )
        )
        runtime_state.redis_client = None
        for module_name in _RELOADED_MODULES:
            importlib.reload(importlib.import_module(module_name))
        self.client = redis.Redis.from_url(TEST_REDIS_URL, decode_responses=True)
        importlib.import_module("iruka_vfs.service")._redis_client = self.client

        self.engine = create_engine(
            "sqlite+pysqlite://",
            future=True,
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=self.engine)
        self.SessionLocal = sessionmaker(bind=self.engine, autoflush=False, autocommit=False, class_=Session)

    def tearDown(self) -> None:
        from iruka_vfs import runtime_state

        for key in self.client.scan_iter(match=f"{self.namespace}:*"):
            self.client.delete(key)
        importlib.import_module("iruka_vfs.service")._redis_client = None
        runtime_state.redis_client = None
        self.client.close()
        self.engine.dispose()

    def _workspace(self, workspace_id: int):
        row = VFSWorkspace(id=workspace_id, tenant_id="test-tenant", runtime_key=f"itest:{workspace_id}", metadata_json={})
        return create_workspace(
            workspace=row,
            tenant_id="test-tenant",
            workspace_seed=build_workspace_seed(
                runtime_key=f"itest:{workspace_id}",
                tenant_id="test-tenant",
                workspace_files={"/workspace/files/demo.txt": "line1\nline2\n"},
            ),
        )

    def _without_background_checkpoints(self):
        """Keep the checkpoint worker from starting, so only workspace.flush() persists."""
        from contextlib import ExitStack
        from unittest.mock import patch

        from iruka_vfs import runtime_state

        stack = ExitStack()
        for module_name in ("iruka_vfs.mirror.checkpoint", "iruka_vfs.integrations.agent.shell"):
            module = importlib.import_module(module_name)
            stack.enter_context(patch.object(module, "ensure_workspace_checkpoint_worker", lambda *args, **kwargs: None))
        runtime_state.workspace_checkpoint_session_maker = self.SessionLocal
        return stack

    def _mirror_keys(self, workspace_id: int) -> list[str]:
        return [
            key
            for key in self.client.scan_iter(match=f"{self.namespace}:*:workspace:{workspace_id}:*")
            if key.rsplit(":", 1)[-1] in {"mirror", "mirror-nodes", "mirror-dirty-nodes"}
        ]

    def _workspace_keys(self, workspace_id: int) -> list[str]:
        return [
            key
            for key in self.client.scan_iter(match=f"{self.namespace}:*")
            if f":workspace:{workspace_id}" in key or key.endswith(f":{workspace_id}")
        ]

    def test_commands_and_host_calls_round_trip_through_redis(self) -> None:
        workspace = self._workspace(1)
        with self.SessionLocal() as db:
            with workspace.agent_session(db, guidance="compact") as shell:
                self.assertEqual(shell.run("cat /workspace/files/demo.txt")["stdout"], "line1\nline2\n")
                shell.run("edit /workspace/files/demo.txt --find line1 --replace LINE1")
                workspace.append(db, "/workspace/meeting/transcript.md", "one\n")
                self.assertEqual(shell.run("tail -n 1 /workspace/meeting/transcript.md")["stdout"], "one\n")
            self.assertEqual(workspace.read_file(db, "/workspace/files/demo.txt"), "LINE1\nline2\n")
            workspace.write(db, "/workspace/notes/a.md", "汉字")
            self.assertEqual(workspace.read_file(db, "/workspace/notes/a.md"), "汉字")
            self.assertTrue(workspace.flush())
            workspace.close(db)

    def test_a_removal_is_kept_in_redis_until_a_save_takes_it_to_the_repository(self) -> None:
        from iruka_vfs.dependency_resolution import resolve_vfs_repositories
        from iruka_vfs.service_ops.state import get_workspace_state_store

        workspace = self._workspace(12)
        with self._without_background_checkpoints(), self.SessionLocal() as db:
            workspace.ensure(db, include_tree=False)
            self.assertTrue(workspace.flush())
            self.assertEqual(workspace.bash(db, "rm /workspace/files/demo.txt")["exit_code"], 0)
            store = get_workspace_state_store()
            self.assertTrue(store.peek_workspace(12, tenant_key="test-tenant").dirty)
            self.assertEqual(len(store.get_workspace_mirror(12, tenant_key="test-tenant").deleted_node_ids), 1)
            names = lambda: [node.name for node in resolve_vfs_repositories().node.list_workspace_nodes(db, 12, "test-tenant")]
            self.assertIn("demo.txt", names())  # the repository changes at the save, like any other change
            self.assertTrue(workspace.flush())
            self.assertNotIn("demo.txt", names())
            self.assertFalse(store.peek_workspace(12, tenant_key="test-tenant").dirty)
            self.assertEqual(store.get_workspace_mirror(12, tenant_key="test-tenant").deleted_node_ids, [])
            workspace.close(db)

    def test_clean_mirror_gets_a_ttl_and_dirty_mirror_loses_it(self) -> None:
        from iruka_vfs import constants

        workspace = self._workspace(2)
        with self._without_background_checkpoints(), self.SessionLocal() as db:
            workspace.ensure(db, include_tree=False)
            self.assertTrue(workspace.flush())
            keys = self._mirror_keys(2)
            self.assertTrue(keys)
            for key in keys:
                ttl = self.client.ttl(key)
                self.assertGreater(ttl, 0, key)
                self.assertLessEqual(ttl, constants.VFS_REDIS_MIRROR_TTL_SECONDS, key)

            workspace.write(db, "/workspace/files/demo.txt", "changed")
            for key in self._mirror_keys(2):
                self.assertEqual(self.client.ttl(key), -1, key)

            self.assertTrue(workspace.flush())
            for key in self._mirror_keys(2):
                self.assertGreater(self.client.ttl(key), 0, key)
            workspace.close(db)

    def test_expired_mirror_is_rebuilt_from_the_repository(self) -> None:
        workspace = self._workspace(5)
        with self.SessionLocal() as db:
            workspace.write(db, "/workspace/notes/kept.md", "kept")
            self.assertTrue(workspace.flush())
            # What Redis does when the TTL of an idle, clean mirror runs out.
            for key in self._workspace_keys(5):
                self.client.delete(key)
            self.assertEqual(workspace.read_file(db, "/workspace/notes/kept.md"), "kept")
            self.assertEqual(workspace.run(db, "cat /workspace/files/demo.txt")["stdout"], "line1\nline2\n")
            workspace.close(db)

    def test_expired_mirror_does_not_reimport_a_renamed_seed_file(self) -> None:
        workspace = self._workspace(13)
        with self._without_background_checkpoints(), self.SessionLocal() as db:
            result = workspace.bash(db, "mv files/demo.txt moved.txt")
            self.assertEqual(result["exit_code"], 0, result["stderr"])
            self.assertTrue(workspace.flush())
            for key in self._workspace_keys(13):
                self.client.delete(key)
            self.assertEqual(workspace.read_directory(db, "."), {"/workspace/moved.txt": "line1\nline2\n"})
            workspace.close(db)

    def test_write_after_the_lock_expired_is_refused(self) -> None:
        import time
        from unittest.mock import patch

        from iruka_vfs import constants
        from iruka_vfs.mirror.mutation import WorkspaceLockLostError, execute_workspace_mirror_transaction

        workspace = self._workspace(6)
        with self._without_background_checkpoints(), self.SessionLocal() as db:
            workspace.write(db, "/workspace/files/demo.txt", "before")

            def slow_then_write(_mirror, _ref):
                time.sleep(1.4)
                workspace.append(db, "/workspace/files/demo.txt", " after")

            with patch.object(constants, "VFS_REDIS_LOCK_TIMEOUT_SECONDS", 1.0):
                with self.assertRaises(WorkspaceLockLostError):
                    execute_workspace_mirror_transaction(6, tenant_key="test-tenant", execute=slow_then_write)
            self.assertEqual(workspace.read_file(db, "/workspace/files/demo.txt"), "before")
            workspace.close(db)

    def test_expiring_base_during_delta_publication_rebuilds_the_snapshot(self) -> None:
        from unittest.mock import patch

        from iruka_vfs import workspace_state_store
        from iruka_vfs.mirror.keys import workspace_mirror_nodes_key
        from iruka_vfs.service_ops.state import get_workspace_state_store

        workspace = self._workspace(15)
        with self._without_background_checkpoints(), self.SessionLocal() as db:
            workspace.ensure(db, include_tree=False)
            store = get_workspace_state_store()
            ref = store.peek_workspace(15, tenant_key="test-tenant").ref
            key = workspace_mirror_nodes_key(store._base_key(ref))
            encode = workspace_state_store.serialize_workspace_mirror_meta

            def expire_base(mirror):
                if mirror.requires_node_delta:
                    self.assertEqual(self.client.pexpire(key, 0), 1)
                return encode(mirror)

            with patch.object(workspace_state_store, "serialize_workspace_mirror_meta", expire_base):
                workspace.write(db, "files/demo.txt", "new")
            self.assertEqual(self.client.ttl(key), -1)
            self.assertEqual(workspace.read_file(db, "files/demo.txt"), "new")
            self.assertTrue(workspace.flush())
            workspace.refresh(db, include_tree=False)
            self.assertEqual(workspace.read_file(db, "files/demo.txt"), "new")
            workspace.close(db)

    def test_lost_lease_between_renewal_and_exec_cannot_publish(self) -> None:
        from unittest.mock import patch

        from iruka_vfs import workspace_state_store
        from iruka_vfs.mirror.keys import workspace_lock_key
        from iruka_vfs.mirror.mutation import WorkspaceLockLostError
        from iruka_vfs.service_ops.state import get_workspace_state_store

        workspace = self._workspace(14)
        with self._without_background_checkpoints(), self.SessionLocal() as db:
            workspace.ensure(db, include_tree=False)
            store = get_workspace_state_store()
            ref = store.peek_workspace(14, tenant_key="test-tenant").ref
            key = workspace_lock_key(store._base_key(ref))
            encode = workspace_state_store.serialize_workspace_mirror_meta

            def lose_lease(mirror):
                payload = encode(mirror)
                # A second owner takes the lease while the first is encoding
                # the payload. No sleeps or dependence on the machine's speed.
                self.client.set(key, "successor", px=10_000)
                return payload

            with patch.object(workspace_state_store, "serialize_workspace_mirror_meta", lose_lease):
                with self.assertRaises(WorkspaceLockLostError):
                    workspace.write(db, "files/demo.txt", "stale")
            self.assertEqual(self.client.get(key), "successor")
            self.assertEqual(workspace.read_file(db, "files/demo.txt"), "line1\nline2\n")
            self.client.delete(key)
            workspace.close(db)

    def test_each_write_renews_the_lock(self) -> None:
        import time
        from unittest.mock import patch

        from iruka_vfs import constants
        from iruka_vfs.mirror.mutation import execute_workspace_mirror_transaction

        workspace = self._workspace(7)
        with self._without_background_checkpoints(), self.SessionLocal() as db:
            workspace.write(db, "/workspace/files/demo.txt", "")

            def several_writes(_mirror, _ref):
                # 1.8 s in total under a 1 s lock: it only survives because writes renew it.
                for part in ("a", "b", "c"):
                    time.sleep(0.6)
                    workspace.append(db, "/workspace/files/demo.txt", part)

            with patch.object(constants, "VFS_REDIS_LOCK_TIMEOUT_SECONDS", 1.0):
                execute_workspace_mirror_transaction(7, tenant_key="test-tenant", execute=several_writes)
            self.assertEqual(workspace.read_file(db, "/workspace/files/demo.txt"), "abc")
            workspace.close(db)

    def test_dead_letters_round_trip(self) -> None:
        import iruka_vfs
        from iruka_vfs.mirror import checkpoint

        workspace = self._workspace(8)
        with self._without_background_checkpoints(), self.SessionLocal() as db:
            workspace.write(db, "/workspace/files/demo.txt", "unsaved")
            workspace_ref = checkpoint.resolve_workspace_ref_for_flush(8, tenant_key="test-tenant")
            for _ in range(int(checkpoint.VFS_CHECKPOINT_MAX_FAILURES)):
                checkpoint._record_checkpoint_failure(
                    workspace_ref, reason="worker-exception", error_payload={"error_message": "boom"}
                )
            self.assertEqual([entry["workspace_id"] for entry in iruka_vfs.list_dead_letter_workspaces()], [8])
            self.assertTrue(iruka_vfs.retry_dead_letter_workspace(8)["flushed"])
            self.assertEqual(iruka_vfs.list_dead_letter_workspaces(), [])
            workspace.close(db)

    def test_history_and_published_changes(self) -> None:
        import json

        import iruka_vfs

        workspace = self._workspace(9)
        pubsub = self.client.pubsub(ignore_subscribe_messages=True)
        pubsub.subscribe(iruka_vfs.workspace_changes_channel())
        self.addCleanup(pubsub.close)
        with self._without_background_checkpoints(), self.SessionLocal() as db:
            workspace.ensure(db, include_tree=False)
            pubsub.get_message(timeout=1.0)  # let the subscription settle
            workspace.write(db, "/workspace/notes/new.md", "draft")
            workspace.write(db, "/workspace/notes/new.md", "final")
            self.assertTrue(workspace.flush())

            received = []
            while len(received) < 3:
                message = pubsub.get_message(timeout=2.0)
                if message is None:
                    break
                received.append(json.loads(message["data"]))
            self.assertEqual(
                [(event["kind"], event["path"]) for event in received],
                [
                    ("created", "/workspace/notes"),
                    ("created", "/workspace/notes/new.md"),
                    ("modified", "/workspace/notes/new.md"),
                ],
            )
            self.assertEqual({event["workspace_id"] for event in received}, {9})

            versions = workspace.history(db, "/workspace/notes/new.md", include_content=True)
            self.assertEqual([entry["content"] for entry in versions], ["final", "draft"])
            self.assertEqual(workspace.restore(db, "/workspace/notes/new.md", 1)["version"], 3)
            self.assertEqual(workspace.read_file(db, "/workspace/notes/new.md"), "draft")
            workspace.close(db)
            self.assertEqual([key for key in self._workspace_keys(9) if not key.endswith(":lock")], [])

    def test_close_leaves_no_workspace_keys(self) -> None:
        workspace = self._workspace(3)
        with self.SessionLocal() as db:
            workspace.run(db, "echo hi >> /workspace/files/demo.txt")
            self.assertTrue(self._mirror_keys(3))
            workspace.close(db)
            self.assertEqual([key for key in self._workspace_keys(3) if not key.endswith(":lock")], [])

    def test_concurrent_appends_lose_nothing(self) -> None:
        workspace = self._workspace(4)
        with self.SessionLocal() as db:
            workspace.append(db, "/workspace/log.txt", "")
        errors: list[BaseException] = []

        def feed(worker: int) -> None:
            try:
                with self.SessionLocal() as other_db:
                    for index in range(15):
                        workspace.append(other_db, "/workspace/log.txt", f"{worker}:{index}\n")
            except BaseException as exc:  # pragma: no cover - reported below
                errors.append(exc)

        threads = [threading.Thread(target=feed, args=(worker,)) for worker in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(errors, [])
        with self.SessionLocal() as db:
            lines = workspace.read_file(db, "/workspace/log.txt").splitlines()
            self.assertEqual(sorted(lines), sorted(f"{worker}:{index}" for worker in range(3) for index in range(15)))
            workspace.close(db)


if __name__ == "__main__":
    unittest.main()
