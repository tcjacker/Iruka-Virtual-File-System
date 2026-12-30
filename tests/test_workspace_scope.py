from __future__ import annotations

import gc
import unittest
import weakref
from dataclasses import replace
from unittest.mock import Mock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from iruka_vfs import add_change_listener, build_workspace_seed, configure_vfs_dependencies, create_workspace, runtime_state
from iruka_vfs.dependencies import get_vfs_dependencies
from iruka_vfs.mirror.context import set_active_workspace_mirror, set_active_workspace_scope, workspace_scope_for_db
from iruka_vfs.sqlalchemy_models import VFSWorkspace
from iruka_vfs.workspace_state_store import RedisWorkspaceStateStore
from tests import test_ephemeral_redis_flow, test_hardening
from tests.support import InMemoryRedis, enforce_foreign_keys, without_background_checkpoints


class WorkspaceScopeTest(unittest.TestCase):
    """The same tenant, workspace id, filenames and node ids in two databases."""

    def setUp(self) -> None:
        self.dbs = test_hardening.TwoDatabasesTest()
        self.dbs.setUp()
        self.addCleanup(self.dbs.doCleanups)
        self.addCleanup(self.dbs.tearDown)

    def _check_isolation(self, *, redis: bool) -> None:
        from iruka_vfs.service_ops.state import get_registered_runtime_seed, get_workspace_state_store

        if redis:
            client = InMemoryRedis()
            configure_vfs_dependencies(replace(
                get_vfs_dependencies(),
                workspace_state_backend="redis",
                workspace_state_store=RedisWorkspaceStateStore(redis_client_factory=lambda: client),
            ))
        store = get_workspace_state_store()
        with without_background_checkpoints(self.dbs.SessionLocal), self.dbs.SessionLocal() as a, self.dbs.OtherSession() as b:
            scope_a, scope_b = workspace_scope_for_db(a), workspace_scope_for_db(b)
            runtime_state.workspace_checkpoint_session_makers.update({
                scope_a: self.dbs.SessionLocal,
                scope_b: self.dbs.OtherSession,
            })
            first = self.dbs._workspace(a, 17, "first")
            mirror = store.get_workspace_mirror(17, tenant_key="test-tenant", scope_key=scope_a)
            # A held copy in the first database must not satisfy a lookup in
            # the second, even before the second has its own mirror.
            if redis:
                token = store.pin_mirror(store.workspace_ref(mirror=mirror), mirror)
            else:
                set_active_workspace_mirror(mirror)
            try:
                set_active_workspace_scope(scope_b)
                self.assertIsNone(store.peek_workspace(17, tenant_key="test-tenant"))
                self.assertIsNone(store.get_workspace_mirror(17, tenant_key="test-tenant"))
                self.assertIsNone(store.get_workspace_mirror(17, tenant_key="other", scope_key=scope_a))
            finally:
                set_active_workspace_scope(None)
                if redis:
                    store.unpin_mirror(token)
                else:
                    set_active_workspace_mirror(None)

            second = self.dbs._workspace(b, 17, "second")
            self.assertEqual(get_registered_runtime_seed(17, "test-tenant", scope_key=scope_a), first.workspace_seed)
            self.assertEqual(get_registered_runtime_seed(17, "test-tenant", scope_key=scope_b), second.workspace_seed)
            self.assertIsNone(get_registered_runtime_seed(17, "test-tenant"))
            path = "/workspace/files/demo.txt"
            self.assertEqual(first.read_file(a, path), "first")
            self.assertEqual(second.read_file(b, path), "second")
            first.append(a, path, "-a")
            second.append(b, path, "-b")
            # The latest mirror now belongs to b. A parameterless flush
            # must still write a, leaving b untouched.
            self.assertTrue(first.flush())
            a.rollback()
            b.rollback()
            self.assertEqual(self.dbs._files(a, 17), {"demo.txt": "first-a"})
            self.assertEqual(self.dbs._files(b, 17), {"demo.txt": "second"})
            self.assertTrue(first.close(a)["released"])
            self.assertEqual(get_registered_runtime_seed(17, "test-tenant"), second.workspace_seed)
            second.append(b, path, "!")
            # A missing scoped mirror must not trigger a fallback to b.
            another = create_workspace(workspace=first.workspace, workspace_seed=first.workspace_seed)
            with self.assertLogs("iruka_vfs.sdk.workspace_handle", level="WARNING") as captured:
                self.assertFalse(another.flush())
            self.assertIn("workspace.flush(db)", captured.output[0])
            with self.assertRaisesRegex(ValueError, "bound to persistence target"):
                another.flush(b)
            with self.assertRaisesRegex(ValueError, "bound to persistence target"):
                another.close(b)
            self.assertTrue(another.flush(a))
            b.rollback()
            self.assertEqual(self.dbs._files(b, 17), {"demo.txt": "second"})
            self.assertTrue(second.flush())
            b.rollback()
            self.assertEqual(self.dbs._files(b, 17), {"demo.txt": "second-b!"})
            second.close(b)

    def test_local_store(self) -> None:
        self._check_isolation(redis=False)

    def test_redis_store(self) -> None:
        self._check_isolation(redis=True)

    def test_handle_listens_only_to_its_bound_database(self) -> None:
        with self.dbs.SessionLocal() as a, self.dbs.OtherSession() as b:
            first = self.dbs._workspace(a, 20, "first")
            second = self.dbs._workspace(b, 20, "second")
            watcher = create_workspace(workspace=first.workspace, workspace_seed=first.workspace_seed)
            observed, all_changes = [], []
            self.addCleanup(watcher.on_change(observed.append))
            self.addCleanup(add_change_listener(all_changes.append, workspace_id=20, tenant_id="test-tenant"))
            first.write(a, "early", "before binding")
            watcher.ensure(a, include_tree=False)
            first.write(a, "first", "one")
            second.write(b, "second", "two")
            self.assertEqual([event["path"] for event in observed], ["/workspace/first"])
            self.assertEqual(set(observed[0]), {"workspace_id", "tenant_id", "path", "node_type", "kind", "version"})
            self.assertEqual(
                [event["path"] for event in all_changes],
                ["/workspace/early", "/workspace/first", "/workspace/second"],
            )
            watcher.close(a)
            first.write(a, "later", "after close")
            self.assertEqual(len(observed), 1)
            first.close(a)
            second.close(b)

    def test_close_releases_callback_that_references_its_handle(self) -> None:
        with self.dbs.SessionLocal() as db:
            handle = self.dbs._workspace(db, 22, "hello")
            callback = Mock(owner=handle)
            callback_ref = weakref.ref(callback)
            stop = handle.on_change(callback)
            del callback
            handle.close(db)
            gc.collect()
            self.assertIsNone(callback_ref())
            stop()

    def test_subscriptions_release_collected_handles_and_callbacks(self) -> None:
        handle = test_hardening._handle(21)
        callback = Mock()
        stop = handle.on_change(callback)
        handle_ref, callback_ref = weakref.ref(handle), weakref.ref(callback)
        del handle, callback
        gc.collect()
        self.assertIsNone(handle_ref())
        self.assertIsNone(callback_ref())
        stop()

    def test_connection_bound_session_uses_its_engine_for_scope_and_workers(self) -> None:
        from iruka_vfs.integrations.agent import shell

        with self.dbs.SessionLocal() as db, self.dbs.engine.connect() as connection, Session(connection) as request:
            handle = self.dbs._workspace(db, 18, "hello")
            self.assertEqual(workspace_scope_for_db(request), workspace_scope_for_db(db))
            with patch.object(shell, "ensure_async_log_worker") as log, patch.object(
                shell, "ensure_workspace_checkpoint_worker"
            ) as checkpoint, patch.object(shell, "ensure_mem_cache_worker") as cache, patch.object(
                shell, "enqueue_virtual_command_log"
            ):
                self.assertEqual(handle.bash(request, "cat files/demo.txt")["stdout"], "hello")
                for worker in (log, checkpoint, cache):
                    self.assertIs(worker.call_args.args[0], self.dbs.engine)
            handle.close(db)

    def test_in_memory_engines_with_the_same_url_are_different_targets(self) -> None:
        for url in ("sqlite://", "sqlite:///:memory:"):
            with self.subTest(url=url):
                first, second = create_engine(url), create_engine(url)
                for engine in (first, second):
                    enforce_foreign_keys(engine)
                    self.addCleanup(engine.dispose)
                with Session(first) as a, Session(second) as b, first.connect() as connection, Session(connection) as request:
                    self.assertEqual(workspace_scope_for_db(a), workspace_scope_for_db(request))
                    self.assertNotEqual(workspace_scope_for_db(a), workspace_scope_for_db(b))
                    handle = test_hardening._handle(19)
                    self.assertTrue(handle.flush(a))
                    with self.assertRaisesRegex(ValueError, "bound to"):
                        handle.flush(b)

    def test_ephemeral_redis_workers_can_share_a_placeholder_url(self) -> None:
        configure_vfs_dependencies(replace(
            get_vfs_dependencies(), runtime_profile="ephemeral-redis", repository_backend="memory",
            workspace_state_backend="redis",
        ))
        first, second = create_engine("sqlite://"), create_engine("sqlite://")
        for engine in (first, second):
            enforce_foreign_keys(engine)
            self.addCleanup(engine.dispose)
        with Session(first) as a, Session(second) as b:
            self.assertEqual(workspace_scope_for_db(a), workspace_scope_for_db(b))


class ListenerContextTest(unittest.TestCase):
    def setUp(self) -> None:
        test_ephemeral_redis_flow.EphemeralRedisFlowTest.setUp(self)
        self.addCleanup(self.engine.dispose)
        self.enterContext(without_background_checkpoints(self.SessionLocal))

    @staticmethod
    def _workspace(workspace_id, tenant, content):
        key = f"scope:{tenant}:{workspace_id}"
        row = VFSWorkspace(id=workspace_id, tenant_id=tenant, runtime_key=key, metadata_json={})
        seed = build_workspace_seed(runtime_key=key, tenant_id=tenant, workspace_files={"x": content})
        return create_workspace(workspace=row, workspace_seed=seed)

    def test_checkpoint_tokens_round_trip_tenant_names_with_separators(self) -> None:
        from iruka_vfs.workspace_state_store import WorkspaceStateRef, _queue_token, _workspace_ref_from_token

        ref = WorkspaceStateRef(tenant_key="team|123|east", workspace_id=102, scope_key="db")
        self.assertEqual(_workspace_ref_from_token(_queue_token(ref)), ref)

    def test_an_observer_read_cannot_redirect_the_rest_of_a_command_chain(self) -> None:
        admin = self._workspace(100, "admin", "admin")
        default = self._workspace(100, "test-tenant", "default")
        observer = self._workspace(101, "test-tenant", "observer")
        seen = []
        with self.SessionLocal() as db:
            admin_session = admin.ensure(db, include_tree=False)["session_id"]
            default_session = default.ensure(db, include_tree=False)["session_id"]
            self.assertNotEqual(admin_session, default_session)
            self.assertEqual(admin.ensure(db, include_tree=False)["session_id"], admin_session)
            observer.ensure(db, include_tree=False)

            def observe(_event):
                seen.append((vars(runtime_state.active_workspace_context).copy(), observer.read_file(db, "x")))
                if len(seen) == 2:
                    raise RuntimeError("observer failed after a nested read")

            self.addCleanup(admin.on_change(observe))
            with self.assertLogs("iruka_vfs.change_events", level="ERROR"):
                command = "echo first >| /workspace/x && echo second >| /workspace/x && echo third >| /workspace/x"
                result = admin.bash(db, command, agent="writer")
            self.assertEqual(result["exit_code"], 0, result["stderr"])
            self.assertEqual(seen, [({}, "observer")] * 3)
            self.assertEqual(admin.read_file(db, "x"), "third\n")
            self.assertEqual(default.read_file(db, "x"), "default")
            for handle in (admin, default, observer):
                handle.close(db)
