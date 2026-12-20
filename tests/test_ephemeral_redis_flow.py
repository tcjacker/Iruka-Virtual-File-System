from __future__ import annotations

import importlib
import time
import unittest
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from iruka_vfs import build_workspace_seed, create_workspace
from iruka_vfs.dependencies import VFSDependencies, configure_vfs_dependencies
from iruka_vfs.runtime_seed import RuntimeSeed
from iruka_vfs.sqlalchemy_models import Base, VFSFileNode, VFSShellCommand, VFSShellSession, VFSWorkspace
from tests.support import InMemoryRedis
from tests.support import without_background_checkpoints as _no_background_checkpoints


def _reload(module_name: str):
    module = importlib.import_module(module_name)
    return importlib.reload(module)


def _configure_ephemeral_redis() -> None:
    configure_vfs_dependencies(
        VFSDependencies(
            settings=SimpleNamespace(
                default_tenant_id="test-tenant",
                redis_key_namespace="test",
                redis_url="redis://localhost:6379/0",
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


class EphemeralRedisFlowTest(unittest.TestCase):
    def setUp(self) -> None:
        _configure_ephemeral_redis()
        self.redis_client = InMemoryRedis()
        self.dependency_resolution = _reload("iruka_vfs.dependency_resolution")
        self.service_state = _reload("iruka_vfs.service_ops.state")
        _reload("iruka_vfs.models")
        _reload("iruka_vfs.pathing.resolution")
        _reload("iruka_vfs.runtime.filesystem")
        _reload("iruka_vfs.runtime.executor")
        _reload("iruka_vfs.runtime.fs_commands")
        _reload("iruka_vfs.runtime.search")
        _reload("iruka_vfs.runtime")
        _reload("iruka_vfs.integrations.agent.shell")
        self.bootstrap = _reload("iruka_vfs.service_ops.bootstrap")
        self.access_mode = _reload("iruka_vfs.service_ops.access_mode")
        self.file_api = _reload("iruka_vfs.service_ops.file_api")
        self.workspace_mirror = _reload("iruka_vfs.workspace_mirror")
        self.checkpoint = _reload("iruka_vfs.mirror.checkpoint")
        self.service = _reload("iruka_vfs.service")
        self.service._redis_client = self.redis_client
        # A background worker left over from an earlier test may have asked for the client
        # while the modules above were being reloaded, and been handed that test's fake,
        # which the state module then keeps. Name this test's client in every place it is
        # looked up, so its keys cannot end up in another test's store.
        from iruka_vfs import runtime_state

        runtime_state.redis_client = self.redis_client
        self.service_state._redis_client = self.redis_client

        self.engine = create_engine(
            "sqlite+pysqlite://",
            future=True,
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=self.engine)
        self.SessionLocal = sessionmaker(bind=self.engine, autoflush=False, autocommit=False, class_=Session)

    def tearDown(self) -> None:
        self.engine.dispose()

    def _wait_for_command_logs(self, expected_count: int, timeout_seconds: float = 2.0) -> list[dict]:
        repositories = self.dependency_resolution.resolve_vfs_repositories()
        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            logs = list(repositories.command_log.state.command_logs.values())
            if len(logs) >= expected_count:
                logs.sort(key=lambda item: int(item["id"]))
                return logs
            time.sleep(0.05)
        logs = list(repositories.command_log.state.command_logs.values())
        logs.sort(key=lambda item: int(item["id"]))
        return logs

    def test_ephemeral_redis_flow_bootstrap_edit_and_command_logging(self) -> None:
        self.addCleanup(_no_background_checkpoints(self.SessionLocal).close)
        workspace = VFSWorkspace(id=401, tenant_id="test-tenant", runtime_key="runtime:e2e-401", metadata_json={})
        runtime_seed = RuntimeSeed(
            runtime_key="runtime:e2e-401",
            tenant_id="test-tenant",
            workspace_files={"/workspace/files/demo.txt": "hello"},
            metadata={},
        )

        with self.SessionLocal() as db:
            scope_key = self.workspace_mirror.workspace_scope_for_db(db)
            snapshot = self.bootstrap.ensure_virtual_workspace(
                db,
                workspace,
                runtime_seed,
                include_tree=False,
                tenant_id="test-tenant",
            )
            self.assertEqual(snapshot["workspace_id"], 401)

            mode = self.access_mode.set_workspace_access_mode(
                db,
                workspace,
                workspace_seed=runtime_seed,
                mode="agent",
                tenant_id="test-tenant",
                flush=False,
            )
            self.assertEqual(mode, "agent")

            first = self.file_api.run_virtual_bash(
                db,
                workspace,
                "cd /workspace/files && pwd && ls && cat demo.txt",
                workspace_seed=runtime_seed,
                tenant_id="test-tenant",
            )
            self.assertEqual(first["exit_code"], 0)
            self.assertEqual(first["cwd"], "/workspace/files")
            self.assertEqual(first["stdout"], "/workspace/files\ndemo.txt\nhello")

            second = self.file_api.run_virtual_bash(
                db,
                workspace,
                "edit /workspace/files/demo.txt --find hello --replace hello-redis",
                workspace_seed=runtime_seed,
                tenant_id="test-tenant",
            )
            self.assertEqual(second["exit_code"], 0)
            self.assertIn("edited 1 occurrence(s)", second["stdout"])

            third = self.file_api.run_virtual_bash(
                db,
                workspace,
                "cat /workspace/files/demo.txt",
                workspace_seed=runtime_seed,
                tenant_id="test-tenant",
            )
            self.assertEqual(third["exit_code"], 0)
            self.assertEqual(third["stdout"], "hello-redis")

        store = self.service_state.get_workspace_state_store()
        self.assertEqual(type(store).__name__, "RedisWorkspaceStateStore")
        mirror = store.get_workspace_mirror(401, tenant_key="test-tenant", scope_key=scope_key)
        self.assertIsNotNone(mirror)
        file_node_id = mirror.path_to_id["/workspace/files/demo.txt"]
        file_node = mirror.nodes[file_node_id]
        self.assertEqual(file_node.content_text, "hello-redis")
        self.assertEqual(int(file_node.version_no), 2)
        self.assertEqual(int(mirror.cwd_node_id), int(mirror.path_to_id["/workspace/files"]))
        self.assertIn(int(file_node_id), mirror.dirty_content_node_ids)
        self.assertTrue(bool(self.redis_client.store))

        runtime_state = importlib.import_module("iruka_vfs.runtime_state")
        runtime_state.workspace_checkpoint_session_maker = self.SessionLocal
        workspace_ref = store.workspace_ref(mirror=mirror)
        self.assertTrue(self.checkpoint.flush_workspace_mirror(None, workspace_ref=workspace_ref))

        refreshed_mirror = store.get_workspace_mirror(401, tenant_key="test-tenant", scope_key=scope_key)
        self.assertIsNotNone(refreshed_mirror)
        self.assertFalse(bool(refreshed_mirror.dirty_content_node_ids))
        repositories = self.dependency_resolution.resolve_vfs_repositories()
        persisted_node = repositories.node.get_node(None, int(file_node_id), "test-tenant")
        self.assertIsNotNone(persisted_node)
        self.assertEqual(persisted_node.content_text, "hello-redis")
        self.assertEqual(int(persisted_node.version_no), 2)

        logs = self._wait_for_command_logs(expected_count=3)
        self.assertEqual(len(logs), 3)
        self.assertEqual(
            [log["raw_cmd"] for log in logs],
            [
                "cd /workspace/files && pwd && ls && cat demo.txt",
                "edit /workspace/files/demo.txt --find hello --replace hello-redis",
                "cat /workspace/files/demo.txt",
            ],
        )
        self.assertEqual(logs[-1]["stdout_text"], "hello-redis")

    def test_host_write_is_immediately_visible_through_redis_store(self) -> None:
        with self.SessionLocal() as db:
            workspace_row = VFSWorkspace(
                tenant_id="test-tenant",
                runtime_key="runtime:redis-host-read",
                metadata_json={},
            )
            db.add(workspace_row)
            db.commit()
            db.refresh(workspace_row)

            workspace = create_workspace(
                workspace=workspace_row,
                tenant_id="test-tenant",
                workspace_seed=build_workspace_seed(
                    runtime_key="runtime:redis-host-read",
                    tenant_id="test-tenant",
                    workspace_files={"/workspace/files/demo.txt": "hello"},
                ),
            )

            workspace.ensure(db)
            workspace.write_file(db, "/workspace/files/demo.txt", "host-updated", overwrite=True)

            self.assertEqual(workspace.read_file(db, "/workspace/files/demo.txt"), "host-updated")

            scope_key = self.workspace_mirror.workspace_scope_for_db(db)
            mirror = self.service_state.get_workspace_state_store().get_workspace_mirror(
                int(workspace_row.id),
                tenant_key="test-tenant",
                scope_key=scope_key,
            )
            self.assertIsNotNone(mirror)
            node = mirror.nodes[mirror.path_to_id["/workspace/files/demo.txt"]]
            self.assertEqual(node.content_text, "host-updated")

    def test_host_write_requires_overwrite_confirmation_in_redis_mode(self) -> None:
        with self.SessionLocal() as db:
            workspace_row = VFSWorkspace(
                tenant_id="test-tenant",
                runtime_key="runtime:redis-host-overwrite",
                metadata_json={},
            )
            db.add(workspace_row)
            db.commit()
            db.refresh(workspace_row)

            workspace = create_workspace(
                workspace=workspace_row,
                tenant_id="test-tenant",
                workspace_seed=build_workspace_seed(
                    runtime_key="runtime:redis-host-overwrite",
                    tenant_id="test-tenant",
                    workspace_files={"/workspace/files/demo.txt": "hello"},
                ),
            )

            workspace.ensure(db)
            conflict = workspace.write_file(db, "/workspace/files/demo.txt", "host-updated")
            self.assertFalse(conflict["ok"])
            self.assertTrue(conflict["conflict"])
            self.assertEqual(conflict["reason"], "already_exists")
            self.assertEqual(workspace.read_file(db, "/workspace/files/demo.txt"), "hello")

            written = workspace.write_file(db, "/workspace/files/demo.txt", "host-updated", overwrite=True)
            self.assertTrue(written["ok"])
            self.assertEqual(workspace.read_file(db, "/workspace/files/demo.txt"), "host-updated")

    def test_append_during_agent_session_and_close_in_redis_mode(self) -> None:
        workspace_row = VFSWorkspace(id=431, tenant_id="test-tenant", runtime_key="runtime:redis-append", metadata_json={})
        workspace = create_workspace(
            workspace=workspace_row,
            tenant_id="test-tenant",
            workspace_seed=build_workspace_seed(
                runtime_key="runtime:redis-append",
                tenant_id="test-tenant",
                workspace_files={"/workspace/files/demo.txt": "hello"},
            ),
        )
        with self.SessionLocal() as db:
            workspace.append(db, "/workspace/meeting/transcript.md", "one\n")
            with workspace.agent_session(db) as shell:
                workspace.append(db, "/workspace/meeting/transcript.md", "two\n")
                shell.run("edit /workspace/meeting/transcript.md --find one --replace ONE")
                workspace.append(db, "/workspace/meeting/transcript.md", "three\n")
                self.assertEqual(shell.run("tail -n 1 /workspace/meeting/transcript.md")["stdout"], "three")
            self.assertEqual(workspace.read_file(db, "/workspace/meeting/transcript.md"), "ONE\ntwo\nthree\n")

            marker = ":workspace:431"
            self.assertTrue(any(marker in str(key) for key in self.redis_client.store))
            payload = workspace.close(db)
            self.assertTrue(payload["released"])
            self.assertGreater(payload["purged"]["nodes"], 0)
            leftovers = [str(key) for key in self.redis_client.store if marker in str(key) and not str(key).endswith(":lock")]
            self.assertEqual(leftovers, [])
            with self.assertRaisesRegex(RuntimeError, "is closed"):
                workspace.read_file(db, "/workspace/files/demo.txt")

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
        marker = f":workspace:{workspace_id}"
        return [
            str(key)
            for key in self.redis_client.store
            if marker in str(key) and str(key).rsplit(":", 1)[-1] in {"mirror", "mirror-nodes", "mirror-dirty-nodes"}
        ]

    def test_clean_mirror_expires_and_dirty_mirror_does_not(self) -> None:
        from iruka_vfs import constants

        workspace_row = VFSWorkspace(id=441, tenant_id="test-tenant", runtime_key="runtime:redis-ttl", metadata_json={})
        workspace = create_workspace(
            workspace=workspace_row,
            tenant_id="test-tenant",
            workspace_seed=build_workspace_seed(
                runtime_key="runtime:redis-ttl",
                tenant_id="test-tenant",
                workspace_files={"/workspace/files/demo.txt": "hello"},
            ),
        )
        with self._without_background_checkpoints(), self.SessionLocal() as db:
            workspace.ensure(db, include_tree=False)
            self.assertTrue(workspace.flush())
            keys = self._mirror_keys(441)
            self.assertTrue(keys)
            ttls = {key: self.redis_client.ttl(key) for key in keys}
            self.assertEqual(set(ttls.values()), {constants.VFS_REDIS_MIRROR_TTL_SECONDS}, ttls)

            workspace.write(db, "/workspace/files/demo.txt", "changed")
            ttls = {key: self.redis_client.ttl(key) for key in self._mirror_keys(441)}
            self.assertEqual(set(ttls.values()), {-1}, ttls)

            self.assertTrue(workspace.flush())
            ttls = {key: self.redis_client.ttl(key) for key in self._mirror_keys(441)}
            self.assertEqual(set(ttls.values()), {constants.VFS_REDIS_MIRROR_TTL_SECONDS}, ttls)
            workspace.close(db)

    def test_flush_without_a_db_session_finds_the_mirror_and_persists(self) -> None:
        workspace_row = VFSWorkspace(id=443, tenant_id="test-tenant", runtime_key="runtime:redis-flush", metadata_json={})
        workspace = create_workspace(
            workspace=workspace_row,
            tenant_id="test-tenant",
            workspace_seed=build_workspace_seed(
                runtime_key="runtime:redis-flush",
                tenant_id="test-tenant",
                workspace_files={"/workspace/files/demo.txt": "hello"},
            ),
        )
        with self._without_background_checkpoints(), self.SessionLocal() as db:
            workspace.write(db, "/workspace/files/demo.txt", "changed")
            workspace.write(db, "/workspace/notes/new.md", "new")
            self.assertTrue(workspace.flush())
            # A second flush has nothing left to do: the first one cleared every dirty mark.
            self.assertTrue(workspace.flush())
            repositories = self.dependency_resolution.resolve_vfs_repositories()
            stored = {
                node.name: node.content_text
                for node in repositories.node.list_workspace_nodes(db, 443, "test-tenant")
                if node.node_type == "file"
            }
            self.assertEqual(stored, {"demo.txt": "changed", "new.md": "new"})
            store = self.service_state.get_workspace_state_store()
            mirror = store.get_workspace_mirror(443, tenant_key="test-tenant")
            self.assertIsNotNone(mirror)
            self.assertFalse(mirror.dirty_content_node_ids or mirror.dirty_structure_node_ids)
            workspace.close(db)

    def test_mirror_ttl_can_be_switched_off(self) -> None:
        from unittest.mock import patch

        from iruka_vfs import constants

        workspace_row = VFSWorkspace(id=442, tenant_id="test-tenant", runtime_key="runtime:redis-nottl", metadata_json={})
        workspace = create_workspace(
            workspace=workspace_row,
            tenant_id="test-tenant",
            workspace_seed=build_workspace_seed(
                runtime_key="runtime:redis-nottl",
                tenant_id="test-tenant",
                workspace_files={"/workspace/files/demo.txt": "hello"},
            ),
        )
        with self.SessionLocal() as db, patch.object(constants, "VFS_REDIS_MIRROR_TTL_SECONDS", 0):
            workspace.ensure(db, include_tree=False)
            self.assertTrue(workspace.flush())
            ttls = {key: self.redis_client.ttl(key) for key in self._mirror_keys(442)}
            self.assertEqual(set(ttls.values()), {-1}, ttls)
            workspace.close(db)

    def test_single_command_chain_reads_back_redis_persisted_edit(self) -> None:
        workspace = VFSWorkspace(id=403, tenant_id="test-tenant", runtime_key="runtime:e2e-403", metadata_json={})
        runtime_seed = RuntimeSeed(
            runtime_key="runtime:e2e-403",
            tenant_id="test-tenant",
            workspace_files={"/workspace/files/demo.txt": "hello"},
            metadata={},
        )

        with self.SessionLocal() as db:
            self.bootstrap.ensure_virtual_workspace(db, workspace, runtime_seed, include_tree=False, tenant_id="test-tenant")
            self.access_mode.set_workspace_access_mode(
                db,
                workspace,
                workspace_seed=runtime_seed,
                mode="agent",
                tenant_id="test-tenant",
                flush=False,
            )
            result = self.file_api.run_virtual_bash(
                db,
                workspace,
                "edit /workspace/files/demo.txt --find hello --replace hello-redis && cat /workspace/files/demo.txt",
                workspace_seed=runtime_seed,
                tenant_id="test-tenant",
            )
            self.assertEqual(result["exit_code"], 0)
            self.assertEqual(result["stdout"], "edited 1 occurrence(s) in /workspace/files/demo.txt -> version 2\nhello-redis")

    def test_high_level_flush_workspace_uses_active_scope(self) -> None:
        self.addCleanup(_no_background_checkpoints(self.SessionLocal).close)
        workspace = VFSWorkspace(id=402, tenant_id="test-tenant", runtime_key="runtime:e2e-402", metadata_json={})
        runtime_seed = RuntimeSeed(
            runtime_key="runtime:e2e-402",
            tenant_id="test-tenant",
            workspace_files={"/workspace/files/demo.txt": "hello"},
            metadata={},
        )

        with self.SessionLocal() as db:
            scope_key = self.workspace_mirror.workspace_scope_for_db(db)
            self.bootstrap.ensure_virtual_workspace(db, workspace, runtime_seed, include_tree=False, tenant_id="test-tenant")
            self.access_mode.set_workspace_access_mode(
                db,
                workspace,
                workspace_seed=runtime_seed,
                mode="agent",
                tenant_id="test-tenant",
                flush=False,
            )
            self.file_api.run_virtual_bash(
                db,
                workspace,
                "edit /workspace/files/demo.txt --find hello --replace flushed-redis",
                workspace_seed=runtime_seed,
                tenant_id="test-tenant",
            )
            mirror = self.service_state.get_workspace_state_store().get_workspace_mirror(
                402,
                tenant_key="test-tenant",
                scope_key=scope_key,
            )
            self.assertIsNotNone(mirror)
            self.assertTrue(bool(mirror.dirty_content_node_ids))
            runtime_state = importlib.import_module("iruka_vfs.runtime_state")
            runtime_state.workspace_checkpoint_session_maker = self.SessionLocal
            self.workspace_mirror.set_active_workspace_scope(scope_key)
            try:
                self.assertTrue(self.file_api.flush_workspace(402, tenant_id="test-tenant"))
            finally:
                self.workspace_mirror.set_active_workspace_scope(None)

        refreshed = self.service_state.get_workspace_state_store().get_workspace_mirror(
            402,
            tenant_key="test-tenant",
            scope_key=scope_key,
        )
        self.assertIsNotNone(refreshed)
        self.assertFalse(bool(refreshed.dirty_content_node_ids))

    def test_redis_checkpoint_queue_round_trips_workspace_ref(self) -> None:
        store = self.service_state.get_workspace_state_store()
        workspace_ref = store.workspace_ref(
            workspace_id=999,
            tenant_key="test-tenant",
            scope_key="scope-1",
        )
        store.enqueue_workspace_checkpoint(workspace_ref, due_at=123.0)
        # The workspace made in setUp may be waiting in the queue too, ahead of this one.
        popped = [store.pop_checkpoint(timeout_seconds=1) for _ in range(3)]
        self.assertIn(workspace_ref, popped)


if __name__ == "__main__":
    unittest.main()
