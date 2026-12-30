from __future__ import annotations

import importlib
import os
import unittest
import uuid
from types import SimpleNamespace

from sqlalchemy import create_engine, delete, event, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from iruka_vfs.dependencies import configure_vfs_dependencies
from iruka_vfs.pgsql_repositories import build_pgsql_repositories
from iruka_vfs.profile_setup import build_profile_dependencies
from iruka_vfs.sqlalchemy_models import Base, VFSFileNode, VFSShellCommand, VFSShellSession, VFSWorkspace


TEST_DATABASE_URL = os.environ.get("VFS_TEST_DATABASE_URL", "").strip()


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _engine_with_search_path(database_url: str, schema_name: str) -> Engine:
    engine = create_engine(database_url, future=True)

    @event.listens_for(engine, "connect")
    def _set_search_path(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute(f"SET search_path TO {_quote_ident(schema_name)}")
        finally:
            cursor.close()
        # SET is transactional: without this commit, a rollback of the first transaction on
        # the connection (a checkpoint that failed, say) would put the search path back.
        dbapi_connection.commit()

    return engine


@unittest.skipUnless(TEST_DATABASE_URL, "VFS_TEST_DATABASE_URL is not set")
class PostgreSQLIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.schema_name = f"itest_vfs_{uuid.uuid4().hex[:12]}"
        admin_engine = create_engine(TEST_DATABASE_URL, future=True)
        with admin_engine.begin() as conn:
            conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {_quote_ident(cls.schema_name)}"))
        admin_engine.dispose()

        cls.engine = _engine_with_search_path(TEST_DATABASE_URL, cls.schema_name)
        Base.metadata.create_all(bind=cls.engine)
        cls.SessionLocal = sessionmaker(bind=cls.engine, autoflush=False, autocommit=False, class_=Session)
        cls.test_tenant = "itest-vfs-pgsql"

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            Base.metadata.drop_all(bind=cls.engine)
        finally:
            cls.engine.dispose()

        admin_engine = create_engine(TEST_DATABASE_URL, future=True)
        with admin_engine.begin() as conn:
            conn.execute(text(f"DROP SCHEMA IF EXISTS {_quote_ident(cls.schema_name)} CASCADE"))
        admin_engine.dispose()

    def setUp(self) -> None:
        self._cleanup_rows()

    def tearDown(self) -> None:
        self._cleanup_rows()

    def _cleanup_rows(self) -> None:
        with self.SessionLocal() as db:
            workspace_ids = list(db.scalars(select(VFSWorkspace.id).where(VFSWorkspace.tenant_id == self.test_tenant)).all())
            if workspace_ids:
                db.execute(delete(VFSShellCommand).where(VFSShellCommand.tenant_id == self.test_tenant))
                db.execute(delete(VFSShellSession).where(VFSShellSession.tenant_id == self.test_tenant))
                db.execute(delete(VFSFileNode).where(VFSFileNode.tenant_id == self.test_tenant))
                db.execute(delete(VFSWorkspace).where(VFSWorkspace.tenant_id == self.test_tenant))
                db.commit()

    def _base_dependencies(self, *, workspace_state_backend: str = "local-memory"):
        return build_profile_dependencies(
            settings=SimpleNamespace(
                default_tenant_id=self.test_tenant,
                redis_key_namespace="test",
                redis_url="redis://localhost:6379/0",
                database_url=TEST_DATABASE_URL,
            ),
            VirtualFileNode=VFSFileNode,
            VirtualShellCommand=VFSShellCommand,
            VirtualShellSession=VFSShellSession,
            load_project_state_payload=lambda *args, **kwargs: {},
            runtime_profile="persistent",
            repository_backend="pgsql",
            workspace_state_backend=workspace_state_backend,
        )

    def test_pgsql_repositories_round_trip_against_real_database(self) -> None:
        repositories = build_pgsql_repositories(self._base_dependencies())
        with self.SessionLocal() as db:
            workspace = VFSWorkspace(
                tenant_id=self.test_tenant,
                runtime_key="runtime:pg-itest",
                metadata_json={},
            )
            db.add(workspace)
            db.commit()
            db.refresh(workspace)

            root = repositories.node.create_node(
                db,
                tenant_key=self.test_tenant,
                workspace_id=int(workspace.id),
                parent_id=None,
                name="",
                node_type="dir",
                content_text="",
                version_no=1,
            )
            docs = repositories.node.create_node(
                db,
                tenant_key=self.test_tenant,
                workspace_id=int(workspace.id),
                parent_id=int(root.id),
                name="docs",
                node_type="dir",
                content_text="",
                version_no=1,
            )
            file_node = repositories.node.create_node(
                db,
                tenant_key=self.test_tenant,
                workspace_id=int(workspace.id),
                parent_id=int(docs.id),
                name="readme.md",
                node_type="file",
                content_text="Hello PostgreSQL",
                version_no=1,
            )
            session = repositories.session.create_session(
                db,
                tenant_key=self.test_tenant,
                workspace_id=int(workspace.id),
                cwd_node_id=int(docs.id),
                env_json={"PWD": "/workspace/docs"},
                status="active",
            )
            db.commit()

            repositories.workspace.update_workspace_metadata(
                db,
                workspace_id=int(workspace.id),
                tenant_key=self.test_tenant,
                metadata_json={"virtual_access_mode": "agent"},
            )
            repositories.session.update_session_cwd(
                db,
                session_id=int(session.id),
                tenant_key=self.test_tenant,
                cwd_node_id=int(root.id),
            )
            repositories.node.update_node_content(
                db,
                node_id=int(file_node.id),
                tenant_key=self.test_tenant,
                parent_id=int(docs.id),
                name="guide.md",
                node_type="file",
                content_text="Hello PostgreSQL world",
                version_no=2,
            )
            command_id = repositories.command_log.create_command_log(
                db,
                {
                    "tenant_id": self.test_tenant,
                    "session_id": int(session.id),
                    "raw_cmd": "cat guide.md",
                    "parsed_json": {},
                    "exit_code": 0,
                    "stdout_text": "Hello PostgreSQL world",
                    "stderr_text": "",
                    "artifacts_json": {},
                },
            )
            repositories.command_log.bulk_insert_command_logs(
                db,
                [
                    {
                        "tenant_id": self.test_tenant,
                        "session_id": int(session.id),
                        "raw_cmd": "pwd",
                        "parsed_json": {},
                        "exit_code": 0,
                        "stdout_text": "/",
                        "stderr_text": "",
                        "artifacts_json": {},
                    }
                ],
            )

            workspace_row = repositories.workspace.get_workspace(db, int(workspace.id), self.test_tenant)
            session_row = repositories.session.get_active_session(db, int(workspace.id), self.test_tenant)
            node_row = repositories.node.get_node(db, int(file_node.id), self.test_tenant)
            search_rows = repositories.node.search_subtree_files(
                db,
                tenant_key=self.test_tenant,
                workspace_id=int(workspace.id),
                root_id=int(root.id),
                pattern="postgresql",
                use_case_insensitive=True,
                use_literal_case_sensitive=False,
            )

            self.assertEqual(workspace_row.metadata_json["virtual_access_mode"], "agent")
            self.assertEqual(int(session_row.cwd_node_id), int(root.id))
            self.assertEqual(node_row.name, "guide.md")
            self.assertEqual(node_row.content_text, "Hello PostgreSQL world")
            self.assertEqual(int(node_row.version_no), 2)
            self.assertGreater(command_id, 0)
            self.assertEqual(len(search_rows), 1)
            self.assertEqual(search_rows[0]["rel_path"], "docs/guide.md")
            log_count = db.query(VFSShellCommand).filter(VFSShellCommand.tenant_id == self.test_tenant).count()
            self.assertEqual(log_count, 2)

    def test_flush_workspace_mirror_persists_dirty_content_to_pgsql(self) -> None:
        configure_vfs_dependencies(self._base_dependencies(workspace_state_backend="local-memory"))
        dependency_resolution = importlib.reload(importlib.import_module("iruka_vfs.dependency_resolution"))
        service_state = importlib.reload(importlib.import_module("iruka_vfs.service_ops.state"))
        importlib.reload(importlib.import_module("iruka_vfs.workspace_mirror"))
        importlib.reload(importlib.import_module("iruka_vfs.service"))
        checkpoint = importlib.reload(importlib.import_module("iruka_vfs.mirror.checkpoint"))
        mirror_api = importlib.import_module("iruka_vfs.workspace_mirror")
        runtime_state = importlib.import_module("iruka_vfs.runtime_state")

        repositories = dependency_resolution.resolve_vfs_repositories()
        with self.SessionLocal() as db:
            workspace = VFSWorkspace(
                tenant_id=self.test_tenant,
                runtime_key="runtime:flush-itest",
                metadata_json={},
            )
            db.add(workspace)
            db.commit()
            db.refresh(workspace)

            root = repositories.node.create_node(
                db,
                tenant_key=self.test_tenant,
                workspace_id=int(workspace.id),
                parent_id=None,
                name="",
                node_type="dir",
                content_text="",
                version_no=1,
            )
            workspace_dir = repositories.node.create_node(
                db,
                tenant_key=self.test_tenant,
                workspace_id=int(workspace.id),
                parent_id=int(root.id),
                name="workspace",
                node_type="dir",
                content_text="",
                version_no=1,
            )
            file_node = repositories.node.create_node(
                db,
                tenant_key=self.test_tenant,
                workspace_id=int(workspace.id),
                parent_id=int(workspace_dir.id),
                name="story.md",
                node_type="file",
                content_text="draft-1",
                version_no=1,
            )
            session = repositories.session.create_session(
                db,
                tenant_key=self.test_tenant,
                workspace_id=int(workspace.id),
                cwd_node_id=int(workspace_dir.id),
                env_json={"PWD": "/workspace"},
                status="active",
            )
            db.commit()

            mirror = mirror_api.build_workspace_mirror(db, workspace, session=session)
            with mirror.lock:
                mirror.nodes[int(file_node.id)].content_text = "draft-2"
                mirror.nodes[int(file_node.id)].version_no = 2
                mirror.dirty_content_node_ids.add(int(file_node.id))
                mirror.revision += 1
            mirror_api.set_workspace_mirror(mirror)

            runtime_state.workspace_checkpoint_session_maker = sessionmaker(
                bind=self.engine,
                autoflush=False,
                autocommit=False,
                class_=Session,
            )

            ok = checkpoint.flush_workspace_mirror(
                None,
                workspace_ref=service_state.get_workspace_state_store().workspace_ref(mirror=mirror),
            )
            self.assertTrue(ok)

        with self.SessionLocal() as verify_db:
            refreshed = repositories.node.get_node(verify_db, int(file_node.id), self.test_tenant)
            self.assertEqual(refreshed.content_text, "draft-2")
            self.assertEqual(int(refreshed.version_no), 2)
            current_mirror = service_state.get_workspace_state_store().get_workspace_mirror(
                int(workspace.id),
                tenant_key=self.test_tenant,
            )
            self.assertFalse(bool(current_mirror.dirty_content_node_ids))

    # --- request transactions and checkpoints -------------------------------------------

    def _converged_workspace(self, db, runtime_key: str, *, commit_row: bool = True):
        from iruka_vfs import build_workspace_seed, create_workspace

        configure_vfs_dependencies(self._base_dependencies(workspace_state_backend="local-memory"))
        for name in (
            "iruka_vfs.dependency_resolution",
            "iruka_vfs.service_ops.state",
            "iruka_vfs.workspace_mirror",
            "iruka_vfs.service",
            "iruka_vfs.mirror.checkpoint",
        ):
            importlib.reload(importlib.import_module(name))
        row = VFSWorkspace(tenant_id=self.test_tenant, runtime_key=runtime_key, metadata_json={})
        db.add(row)
        if commit_row:
            db.commit()
            db.refresh(row)
        seed = build_workspace_seed(
            runtime_key=runtime_key,
            tenant_id=self.test_tenant,
            workspace_files={"/workspace/files/demo.txt": "hello"},
        )
        return create_workspace(workspace=row, tenant_id=self.test_tenant, workspace_seed=seed)

    def _run_bounded(self, body, seconds: float = 30.0) -> None:
        """Run ``body`` in a thread so that a deadlock fails the test instead of hanging it."""
        import threading

        failures: list[BaseException] = []

        def target() -> None:
            try:
                body()
            except BaseException as exc:  # noqa: BLE001 - reported below
                failures.append(exc)

        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        thread.join(seconds)
        self.assertFalse(thread.is_alive(), "the request and the checkpoint are waiting on each other")
        if failures:
            raise failures[0]

    def test_autoflush_session_does_not_block_checkpoints(self) -> None:
        # The default sessionmaker (autoflush=True) flushes pending changes before each query.
        # A mode switch must therefore leave nothing pending on the request session, or the
        # checkpoint would wait on that row while the request waits for the workspace lock.
        AutoflushSession = sessionmaker(bind=self.engine, class_=Session)

        def body() -> None:
            with AutoflushSession() as db:
                workspace = self._converged_workspace(db, "runtime:autoflush")
                workspace.ensure(db, include_tree=False)
                db.commit()
                for index in range(5):
                    result = workspace.run(db, f"echo {index} >> /workspace/files/log.txt")
                    self.assertEqual(result["exit_code"], 0)
                    self.assertEqual(list(db.dirty), [])
                    self.assertTrue(workspace.flush())
                workspace.write(db, "/workspace/notes/n.md", "note")
                self.assertTrue(workspace.flush())
                db.commit()
                workspace_id = int(workspace.workspace.id)
            with self.SessionLocal() as db:
                files = {
                    row.name: row.content_text
                    for row in db.scalars(
                        select(VFSFileNode).where(
                            VFSFileNode.workspace_id == workspace_id, VFSFileNode.node_type == "file"
                        )
                    )
                }
                self.assertEqual(files, {"demo.txt": "hello", "log.txt": "0\n1\n2\n3\n4\n", "n.md": "note"})
                stored = db.get(VFSWorkspace, workspace_id)
                self.assertNotIn("virtual_access_mode", stored.metadata_json or {})

        self._run_bounded(body)

    def test_ensure_refuses_a_workspace_row_that_is_not_committed(self) -> None:
        # The workspace is set up on a connection of the library's own, which cannot see a row
        # the request has only added. Said at once, instead of a mirror with nothing behind it.
        import iruka_vfs
        from iruka_vfs.service_ops.state import get_workspace_state_store

        def body() -> None:
            with self.SessionLocal() as db:
                workspace = self._converged_workspace(db, "runtime:uncommitted", commit_row=False)
                db.flush()
                workspace_id = int(workspace.workspace.id)
                for setup in (workspace.ensure, workspace.bootstrap_snapshot):
                    with self.assertRaisesRegex(iruka_vfs.WorkspaceNotCommittedError, "commit the transaction"):
                        setup(db, include_tree=False)
                self.assertIsNone(get_workspace_state_store().peek_workspace(workspace_id, tenant_key=self.test_tenant))
                self.assertEqual(self._stored_files(workspace_id), {})
                db.commit()
                workspace.ensure(db, include_tree=False)
                self.assertEqual(self._stored_files(workspace_id), {"demo.txt": "hello"})
                workspace.flush()

        self._run_bounded(body)

    def test_setup_is_in_the_database_before_the_request_commits(self) -> None:
        # ensure() has committed the rows itself, so a save and a command log made before the
        # request's own commit find them. Neither has to wait for that commit or guess at it.
        import time

        def logged(workspace_id: int) -> list[str]:
            with self.SessionLocal() as other:
                return list(
                    other.scalars(
                        select(VFSShellCommand.raw_cmd)
                        .join(VFSShellSession, VFSShellSession.id == VFSShellCommand.session_id)
                        .where(VFSShellSession.workspace_id == workspace_id)
                        .order_by(VFSShellCommand.id)
                    )
                )

        def body() -> None:
            with self.SessionLocal() as db:
                workspace = self._converged_workspace(db, "runtime:committed-setup")
                workspace_id = int(workspace.workspace.id)
                workspace.ensure(db, include_tree=False)
                self.assertEqual((list(db.new), list(db.dirty)), ([], []))  # nothing pending on the request
                self.assertEqual(self._stored_files(workspace_id), {"demo.txt": "hello"})
                self.assertEqual(workspace.run(db, "echo hi > /workspace/files/new.txt")["exit_code"], 0)
                workspace.write(db, "/workspace/files/demo.txt", "changed")
                self.assertTrue(workspace.flush())
                self.assertEqual(self._stored_files(workspace_id), {"demo.txt": "changed", "new.txt": "hi\n"})
                deadline = time.time() + 10
                while time.time() < deadline and not logged(workspace_id):
                    time.sleep(0.2)
                self.assertEqual(logged(workspace_id), ["echo hi > /workspace/files/new.txt"])

        self._run_bounded(body)

    def test_setup_outlives_a_rollback_of_the_request(self) -> None:
        def body() -> None:
            with self.SessionLocal() as db:
                workspace = self._converged_workspace(db, "runtime:rolled-back")
                workspace_id = int(workspace.workspace.id)
                workspace.ensure(db, include_tree=False)
                workspace.write(db, "/workspace/files/demo.txt", "changed")
                db.rollback()  # the request failed; the process and its mirror live on
                self.assertTrue(workspace.flush())
                self.assertEqual(self._stored_files(workspace_id), {"demo.txt": "changed"})

        self._run_bounded(body)

    def test_a_mirror_whose_rows_were_deleted_is_not_reported_as_saved(self) -> None:
        def body() -> None:
            with self.SessionLocal() as db:
                workspace = self._converged_workspace(db, "runtime:rows-deleted")
                workspace_id = int(workspace.workspace.id)
                workspace.ensure(db, include_tree=False)
                workspace.write(db, "/workspace/files/demo.txt", "changed")
                db.execute(delete(VFSShellSession).where(VFSShellSession.workspace_id == workspace_id))
                db.execute(delete(VFSFileNode).where(VFSFileNode.workspace_id == workspace_id))
                db.commit()
                with self.assertLogs("iruka_vfs.mirror.checkpoint", level="ERROR") as logs:
                    self.assertFalse(workspace.flush())
                self.assertTrue(any("neither its shell session nor its root directory" in line for line in logs.output))
                self.assertEqual(self._stored_files(workspace_id), {})

        self._run_bounded(body)

    def test_refresh_uses_committed_rows_while_the_request_has_an_open_edit(self) -> None:
        def body() -> None:
            with self.SessionLocal() as db:
                workspace = self._converged_workspace(db, "runtime:refresh-isolation")
                workspace.ensure(db, include_tree=False)
                node = db.scalar(select(VFSFileNode).where(
                    VFSFileNode.workspace_id == workspace.workspace_id, VFSFileNode.name == "demo.txt"
                ))
                node.content_text = "request-only"
                db.flush()
                workspace.refresh(db, include_tree=False)
                self.assertEqual(workspace.read_file(db, "files/demo.txt"), "hello")
                db.rollback()
                self.assertEqual(node.content_text, "hello")
                workspace.close(db)

        self._run_bounded(body)

    def test_swapped_names_and_a_recreated_path_commit_together(self) -> None:
        from unittest.mock import patch

        from iruka_vfs.mirror import checkpoint
        from tests.support import without_background_checkpoints

        def body() -> None:
            with self.SessionLocal() as db:
                workspace = self._converged_workspace(db, "runtime:reused-paths")
                with without_background_checkpoints(self.SessionLocal), patch.object(checkpoint, "MEMORY_CACHE_FLUSH_BATCH", 1):
                    workspace.write(db, "a", "A")
                    workspace.write(db, "b", "B")
                    self.assertTrue(workspace.flush())
                    result = workspace.bash(
                        db, "mv a tmp && mv b a && mv tmp b && rm files/demo.txt && echo replacement > files/demo.txt"
                    )
                    self.assertEqual(result["exit_code"], 0, result["stderr"])
                    self.assertTrue(workspace.flush())
                    self.assertEqual(self._stored_files(workspace.workspace_id), {
                        "a": "B", "b": "A", "demo.txt": "replacement\n",
                    })
                    workspace.close(db)

        self._run_bounded(body)

    def test_removed_and_moved_files_reach_the_database(self) -> None:
        def body() -> None:
            with self.SessionLocal() as db:
                workspace = self._converged_workspace(db, "runtime:deletes")
                workspace_id = int(workspace.workspace.id)
                workspace.ensure(db, include_tree=False)
                workspace.write(db, "/workspace/tmp/deep/a.txt", "a")
                workspace.write(db, "/workspace/tmp/keep.txt", "keep")
                workspace.write(db, "/workspace/old.txt", "old")
                self.assertEqual(workspace.run(db, "cd /workspace/tmp")["exit_code"], 0)  # saved: the session row names it
                commands = (
                    "cd /workspace && mv tmp/keep.txt keep.txt && rm -r tmp && rm files/demo.txt"
                    " && echo new > new.txt && mv new.txt old.txt"
                )
                result = workspace.run(db, commands)
                self.assertEqual((result["exit_code"], result["stderr"]), (0, ""))
                self.assertEqual((list(db.new), list(db.dirty), list(db.deleted)), ([], [], []))
                db.rollback()  # and none of it depends on the request's transaction
                self.assertTrue(workspace.flush())
                self.assertEqual(self._stored_files(workspace_id), {"keep.txt": "keep", "old.txt": "new\n"})
            with self.SessionLocal() as other:
                directories = sorted(
                    other.scalars(
                        select(VFSFileNode.name).where(
                            VFSFileNode.workspace_id == workspace_id, VFSFileNode.node_type == "dir"
                        )
                    )
                )
                self.assertEqual(directories, ["", "files", "workspace"])

        self._run_bounded(body)

    def test_setup_gives_up_on_a_workspace_row_the_request_holds_locked(self) -> None:
        from unittest.mock import patch

        from sqlalchemy.exc import OperationalError

        from iruka_vfs import constants
        from iruka_vfs.service_ops.state import get_workspace_state_store

        def body() -> None:
            with self.SessionLocal() as db, patch.object(constants, "VFS_CHECKPOINT_DB_LOCK_TIMEOUT_MS", 200):
                workspace = self._converged_workspace(db, "runtime:locked-row")
                workspace_id = int(workspace.workspace.id)
                db.execute(select(VFSWorkspace.id).where(VFSWorkspace.id == workspace_id).with_for_update())
                with self.assertRaises(OperationalError) as raised:
                    workspace.ensure(db, include_tree=False)
                self.assertTrue(any("locked by another transaction" in note for note in raised.exception.__notes__))
                self.assertIsNone(get_workspace_state_store().peek_workspace(workspace_id, tenant_key=self.test_tenant))
                self.assertEqual(self._stored_files(workspace_id), {})
                db.commit()
                workspace.ensure(db, include_tree=False)
                self.assertEqual(self._stored_files(workspace_id), {"demo.txt": "hello"})
                workspace.flush()

        self._run_bounded(body)

    def test_a_row_lock_held_by_the_request_times_out_instead_of_hanging(self) -> None:
        from unittest.mock import patch

        from iruka_vfs import constants

        def body() -> None:
            with self.SessionLocal() as db, patch.object(constants, "VFS_CHECKPOINT_DB_LOCK_TIMEOUT_MS", 200):
                workspace = self._converged_workspace(db, "runtime:row-lock")
                workspace.ensure(db, include_tree=False)
                db.commit()
                workspace_id = int(workspace.workspace.id)
                # The host's own transaction locks the rows the checkpoint has to update.
                db.execute(
                    text("SELECT id FROM virtual_file_nodes WHERE workspace_id = :id FOR UPDATE"),
                    {"id": workspace_id},
                )
                workspace.write(db, "/workspace/files/demo.txt", "changed")
                with self.assertLogs("iruka_vfs.mirror.checkpoint", level="WARNING") as logs:
                    self.assertFalse(workspace.flush())
                self.assertTrue(any("checkpoint postponed" in line for line in logs.output))
                self.assertEqual(self._stored_files(workspace_id), {"demo.txt": "hello"})
                db.commit()
                self.assertTrue(workspace.flush())
                self.assertEqual(self._stored_files(workspace_id), {"demo.txt": "changed"})

        self._run_bounded(body)

    def _stored_files(self, workspace_id: int) -> dict[str, str]:
        with self.SessionLocal() as db:
            return {
                row.name: row.content_text
                for row in db.scalars(
                    select(VFSFileNode).where(
                        VFSFileNode.workspace_id == workspace_id, VFSFileNode.node_type == "file"
                    )
                )
            }


if __name__ == "__main__":
    unittest.main()
