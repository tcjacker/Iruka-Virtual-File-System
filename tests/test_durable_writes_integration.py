"""A successful synchronous write survives process exit and a lost or stale Redis."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import create_engine, event, select, text
from sqlalchemy.orm import Session, sessionmaker

from iruka_vfs import build_workspace_seed, configure_vfs_dependencies, create_workspace
from iruka_vfs.dependencies import VFSDependencies
from iruka_vfs.sqlalchemy_models import Base, VFSFileNode, VFSShellSession, VFSWorkspace
from tests.support import without_background_checkpoints
from tests.test_checkpoint_crash_integration import POSTGRES_URL, REDIS_URL, _engine
from tests.test_pgsql_integration import _quote_ident


TENANT = "durable-writes"
SEED = {"archive/remove.txt": "obsolete", "archive/keep.txt": "retained"}
FIRST = "第一行\n"
SECOND = FIRST + "second line\n"
THIRD = SECOND + "third line\n"
EXIT_CODES = {
    "write": 71, "append": 72, "bash": 73, "after_commit": 74,
    "agent_after_commit": 75, "consumer_crash": 76,
}


def _versions(work, db, path):
    return [(item["version"], item["content"]) for item in work.history(db, path, include_content=True)]


def _agent_recovery(stage, work, db, check):
    path = "/workspace/drafts/chapter"
    if stage == "agent_after_commit":
        check.assertEqual(work.bash(db, "cd archive", agent="reviewer")["cwd"], "/workspace/archive")
        # Both the file and the writer's cwd have temporary ids in this command.
        # Stop before the ids or any version of the chapter reaches Redis.
        event.listen(Session, "after_commit", lambda _session: os._exit(EXIT_CODES[stage]))
        work.bash(db, "mkdir drafts && cd drafts && echo first > chapter && echo second >> chapter", agent="writer")
        raise AssertionError("agent command never reached COMMIT")

    # A new consumer can read the journal before its first workspace access
    # repairs a missing or stale mirror. Redirect creates the empty v1 first.
    changes = work.read_changes(db)
    history = [(3, "first\nsecond\n"), (2, "first\n"), (1, "")]
    if stage == "restored":
        history.insert(0, (4, "first\n"))
    check.assertEqual(_versions(work, db, path), history)
    reviewer = work.bash(db, "pwd", agent="reviewer")
    check.assertEqual((reviewer["stdout"], reviewer["modified_paths"]), ("/workspace/archive", []))
    writer = work.bash(db, "pwd", agent="writer")
    check.assertEqual((writer["stdout"], writer["modified_paths"]), ("/workspace/drafts", [path]))
    verification = writer["task_guidance"]["verification"]
    check.assertEqual([item["sequence"] for item in changes], list(range(1, len(changes) + 1)))
    check.assertEqual(len({item["event_id"] for item in changes}), len(changes))
    chapter_changes = [item for item in changes if item["path"] == path]
    check.assertEqual([item["version"] for item in chapter_changes], list(range(1, len(history) + 1)))
    check.assertEqual(changes[-1], chapter_changes[-1])
    received = []
    if stage == "consumer_crash":
        check.assertEqual(verification["pending_verification_paths"], [path])
        # Readback changes only the named agent's guidance. It must survive
        # another process exit despite there being no file edit to save.
        check.assertEqual(work.bash(db, "cat chapter", agent="writer")["stdout"], history[0][1])
        work.deliver_changes(db, consumer="indexer", callback=received.append, limit=len(changes) - 1)
        check.assertEqual(received, changes[:-1])

        def crash_during_delivery(change):
            check.assertEqual(change, changes[-1])
            print(json.dumps(change), flush=True)
            os._exit(EXIT_CODES[stage])

        work.deliver_changes(db, consumer="indexer", callback=crash_during_delivery)
        raise AssertionError("consumer did not receive the final event")

    check.assertEqual(verification["verified_paths"], [path])
    check.assertEqual(verification["pending_verification_paths"], [])
    check.assertEqual(work.deliver_changes(db, consumer="indexer", callback=received.append), 1)
    check.assertEqual(received, [changes[-1]])
    if stage == "replay":
        print(json.dumps(received[0]), flush=True)
        restored = work.restore(db, path, 2)
        check.assertEqual((restored["version"], restored["restored_from"]), (4, 2))
    else:
        check.assertEqual(stage, "restored")
        check.assertEqual(work.deliver_changes(db, consumer="indexer", callback=received.append), 0)
        check.assertEqual(work.read_changes(db, after=changes[-2]["sequence"]), received)


def _worker(stage: str, namespace: str, schema: str) -> None:
    from iruka_vfs.integrations.agent import shell

    url = os.environ["IRUKA_DURABLE_DB_URL"]
    engine = _engine(url, schema)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    settings = SimpleNamespace(
        default_tenant_id=TENANT, database_url=url, redis_url=REDIS_URL, redis_key_namespace=namespace,
    )
    configure_vfs_dependencies(VFSDependencies(
        settings=settings, repository_backend="pgsql" if schema else "sqlalchemy",
        workspace_state_backend="redis", durability="sync",
    ))
    check = unittest.TestCase()
    with without_background_checkpoints(sessions) as stack, sessions() as db:
        stack.enter_context(patch.object(shell, "ensure_async_log_worker"))
        stack.enter_context(patch.object(shell, "enqueue_virtual_command_log"))
        row = db.get(VFSWorkspace, 1)
        seed = build_workspace_seed(runtime_key=row.runtime_key, tenant_id=TENANT, workspace_files=SEED)
        work = create_workspace(workspace=row, workspace_seed=seed)
        if stage not in {"consumer_crash", "replay", "restored"}:
            work.ensure(db, include_tree=False)
        db.commit()

        if stage == "write":
            result = work.write(db, "archive/nested/notes.txt", FIRST)
            check.assertEqual((result["created"], result["version"]), (True, 1))
        elif stage == "append":
            result = work.append(db, "archive/nested/notes.txt", "second line\n")
            check.assertEqual((result["created"], result["version"]), (False, 2))
        elif stage == "after_commit":
            # The VFS commits on a private session. Stop at the driver's
            # successful COMMIT, before publishing the replacement mirror.
            event.listen(Session, "after_commit", lambda _session: os._exit(EXIT_CODES[stage]))
            work.append(db, "archive/nested/notes.txt", "second line\n")
            raise AssertionError("append never reached the SQL commit hook")
        elif stage == "resume":
            path = "archive/nested/notes.txt"
            check.assertEqual(work.read_file(db, path), SECOND)
            check.assertEqual(_versions(work, db, path), [(2, SECOND), (1, FIRST)])
            result = work.append(db, path, "third line\n")
            check.assertEqual((result["created"], result["version"]), (False, 3))
            check.assertEqual(work.read_file(db, path), THIRD)
            check.assertTrue(work.flush(db))
        elif stage == "bash":
            result = work.bash(db, "mv archive published && rm published/remove.txt && cd published/nested")
            check.assertEqual(result["exit_code"], 0, result["stderr"])
        elif stage == "verify":
            # Check the first reads, before any explicit flush or refresh.
            check.assertEqual(work.read_directory(db, "/workspace"), {
                "/workspace/published/keep.txt": "retained",
                "/workspace/published/nested/notes.txt": SECOND,
            })
            check.assertEqual([item["name"] for item in work.file_tree(db)["children"]], ["published"])
            check.assertEqual(_versions(work, db, "published/nested/notes.txt"), [(2, SECOND), (1, FIRST)])
            result = work.bash(db, "pwd")
            check.assertEqual(result["exit_code"], 0, result["stderr"])
            check.assertEqual(result["stdout"].strip(), "/workspace/published/nested")
            check.assertTrue(work.flush(db))
        else:
            _agent_recovery(stage, work, db, check)
        if stage in EXIT_CODES:
            # No flush, close, request commit, worker or shutdown hook can help.
            os._exit(EXIT_CODES[stage])
    engine.dispose()


@unittest.skipUnless(REDIS_URL, "VFS_TEST_REDIS_URL is not set")
class DurableWritesIntegrationTest(unittest.TestCase):
    def setUp(self):
        import redis

        self.namespace = f"iruka-sync-{uuid.uuid4().hex}"
        self.client = redis.Redis.from_url(REDIS_URL, decode_responses=False, socket_timeout=5)
        self.addCleanup(self.client.close)
        self.addCleanup(self._lose_redis)

    def _lose_redis(self):
        keys = list(self.client.scan_iter(match=f"{self.namespace}:*"))
        if keys:
            self.client.delete(*keys)

    def _run_worker(self, stage: str):
        result = subprocess.run(
            [sys.executable, "-m", "tests.test_durable_writes_integration", stage, self.namespace, self.schema],
            cwd=Path(__file__).resolve().parents[1],
            env={
                **os.environ, "IRUKA_DURABLE_DB_URL": self.url, "VFS_ASYNC_COMMAND_LOGGING": "1",
                "VFS_REDIS_LOCK_TIMEOUT_SECONDS": "1", "VFS_REDIS_LOCK_WAIT_SECONDS": "5",
                "VFS_REDIS_SHARD_MIN_NODES": str(getattr(self, "shard_threshold", 4096)),
            },
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(result.returncode, EXIT_CODES.get(stage, 0), result.stderr or result.stdout)
        return result.stdout

    def _assert_committed(self, stage: str):
        # This observer never configures the VFS or runs a checkpoint.
        moved = stage in {"bash", "verify"}
        top = "published" if moved else "archive"
        with Session(self.engine) as db:
            nodes = db.scalars(select(VFSFileNode).where(VFSFileNode.workspace_id == 1)).all()
            expected = ["", "workspace", top, "nested", "notes.txt", "keep.txt"]
            if not moved:
                expected.append("remove.txt")
            self.assertCountEqual([node.name for node in nodes], expected)
            by_name = {node.name: node for node in nodes}
            self.assertIsNone(by_name[""].parent_id)
            self.assertEqual(by_name["workspace"].parent_id, by_name[""].id)
            self.assertEqual(by_name[top].parent_id, by_name["workspace"].id)
            self.assertEqual(by_name["nested"].parent_id, by_name[top].id)
            self.assertEqual(by_name["keep.txt"].parent_id, by_name[top].id)
            self.assertEqual(by_name["keep.txt"].content_text, "retained")
            note = by_name["notes.txt"]
            self.assertEqual(note.parent_id, by_name["nested"].id)
            expected_note = {"write": (FIRST, 1), "resume": (THIRD, 3)}.get(stage, (SECOND, 2))
            self.assertEqual((note.content_text, note.version_no), expected_note)
            session = db.scalars(select(VFSShellSession).where(VFSShellSession.workspace_id == 1)).one()
            self.assertEqual(session.cwd_node_id, by_name["nested" if moved else "workspace"].id)
            return note.id, session.env_json["_iruka_checkpoint_v1"]["id"]

    def _setup_workspace(self, url: str, schema: str = ""):
        self.url, self.schema = url, schema
        self.engine = _engine(url, schema)
        self.addCleanup(self.engine.dispose)
        if schema:
            # Exercise the published upgrade SQL against an existing PostgreSQL
            # schema. Applying it twice must also leave all constraints usable.
            additions = {"virtual_file_versions", "virtual_named_agents", "virtual_change_events", "virtual_change_cursors",
                         "virtual_background_writes", "virtual_background_nodes"}
            prior = [table for table in Base.metadata.sorted_tables if table.name not in additions]
            Base.metadata.create_all(self.engine, tables=prior)
            migration = Path(__file__).resolve().parents[1] / "sql" / "virtual_fs_sync_postgresql.sql"
            with self.engine.begin() as connection:
                for _ in range(2):
                    connection.exec_driver_sql(migration.read_text(encoding="utf-8"))
        else:
            Base.metadata.create_all(self.engine)
        with Session(self.engine) as db:
            db.add(VFSWorkspace(id=1, tenant_id=TENANT, runtime_key="sync-test"))
            db.commit()

    def _clean_redis_backup(self, receipt):
        backup = {key: self.client.dump(key) for key in self.client.scan_iter(match=f"{self.namespace}:*")}
        mirrors = [json.loads(self.client.get(key)) for key in backup if key.endswith(b":mirror")]
        self.assertEqual(len(mirrors), 1)
        self.assertEqual(mirrors[0]["committed_checkpoint_id"], receipt)
        self.assertFalse(mirrors[0].get("pending_checkpoint_id"))
        self.assertFalse(mirrors[0]["dirty_structure_node_ids"] or mirrors[0]["dirty_content_node_ids"])
        self.assertFalse(mirrors[0].get("dirty_session") or mirrors[0].get("dirty_workspace_metadata"))
        return backup

    def _check_interrupted_publication(self):
        self._run_worker("write")
        note_id, first_receipt = self._assert_committed("write")
        original = self._clean_redis_backup(first_receipt)
        # Redis can serialize the same hash in a different field order.
        shards = {key: self.client.hgetall(key) for key in original if key.endswith(b":mirror-shards")}
        self._run_worker("after_commit")
        saved_id, second_receipt = self._assert_committed("after_commit")
        self.assertEqual(saved_id, note_id)
        self.assertNotEqual(second_receipt, first_receipt)
        # Do not evict or repair anything here, even the dead writer's lock.
        # Every previous value (including each hash field) must be unchanged.
        for key, value in original.items():
            if key in shards:
                self.assertEqual(self.client.hgetall(key), shards[key])
            else:
                self.assertEqual(self.client.dump(key), value)
        self._run_worker("resume")
        final_id, third_receipt = self._assert_committed("resume")
        self.assertEqual(final_id, note_id)
        self.assertNotEqual(third_receipt, second_receipt)
        self._clean_redis_backup(third_receipt)

    def _check_redis_loss(self):
        self._run_worker("write")
        _, receipt = self._assert_committed("write")
        # A restarted Redis might load its most recent backup, which contains a
        # perfectly valid, clean mirror of the *old* state. Retain that snapshot.
        backup = self._clean_redis_backup(receipt)
        for stage in ("append", "bash"):
            self._lose_redis()
            self._run_worker(stage)
            self._assert_committed(stage)

        for stale in (True, False):
            with self.subTest(stale_backup=stale):
                self._lose_redis()
                if stale:
                    for key, value in backup.items():
                        self.client.restore(key, 0, value)
                self._run_worker("verify")
                self._assert_committed("verify")

    def _setup_sqlite(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self._setup_workspace(f"sqlite+pysqlite:///{folder}/durable.db")

    def _check_agent_recovery(self):
        self._run_worker("write")
        _, receipt = self._assert_committed("write")
        backup = self._clean_redis_backup(receipt)
        self._run_worker("agent_after_commit")
        # The first consumer sees a committed edit never published to Redis.
        unconfirmed = json.loads(self._run_worker("consumer_crash"))
        self._lose_redis()
        for key, value in backup.items():
            self.client.restore(key, 0, value)
        # Restoring a snapshot older than both agents cannot roll back the
        # consumer's acknowledged prefix or change the identity of its retry.
        self.assertEqual(json.loads(self._run_worker("replay")), unconfirmed)
        self._lose_redis()
        self._run_worker("restored")

    def _setup_postgres(self):
        if not POSTGRES_URL:
            self.skipTest("VFS_TEST_DATABASE_URL is not set")
        schema = f"iruka_sync_{uuid.uuid4().hex}"
        admin = create_engine(POSTGRES_URL)
        self.addCleanup(admin.dispose)
        with admin.begin() as conn:
            conn.execute(text(f"CREATE SCHEMA {_quote_ident(schema)}"))

        def drop_schema():
            with admin.begin() as conn:
                conn.execute(text(f"DROP SCHEMA {_quote_ident(schema)} CASCADE"))

        self.addCleanup(drop_schema)
        self._setup_workspace(POSTGRES_URL, schema)

    def test_sqlite_durable_writes(self):
        self._setup_sqlite()
        self._check_redis_loss()

    def test_postgres_durable_writes(self):
        self._setup_postgres()
        self._check_redis_loss()

    def test_sqlite_history_agents_and_unacknowledged_delivery_survive_crashes(self):
        self._setup_sqlite()
        self._check_agent_recovery()

    def test_sharded_postgres_history_agents_and_unacknowledged_delivery_survive_crashes(self):
        self._setup_postgres()
        self.shard_threshold = 1
        self._check_agent_recovery()

    def test_sqlite_crash_between_commit_and_publication(self):
        self._setup_sqlite()
        self._check_interrupted_publication()

    def test_postgres_crash_between_commit_and_publication(self):
        self._setup_postgres()
        self._check_interrupted_publication()

    def test_missing_shard_is_rebuilt_before_next_synchronous_edit(self):
        self._setup_sqlite()
        self.shard_threshold = 1
        self._run_worker("write")
        self._run_worker("append")
        note, _ = self._assert_committed("append")
        key, = self.client.scan_iter(match=f"{self.namespace}:*:mirror-shards")
        node_field = next(field for field in self.client.hkeys(key) if field.startswith(b"n"))
        self.assertEqual(self.client.hdel(key, node_field), 1)
        self._run_worker("resume")
        saved, receipt = self._assert_committed("resume")
        self.assertEqual(saved, note)
        self._clean_redis_backup(receipt)

    def test_sharded_processes_recover_after_crash_and_continue_editing(self):
        self._setup_postgres()
        self.shard_threshold = 1
        self._check_interrupted_publication()


if __name__ == "__main__" and "IRUKA_DURABLE_DB_URL" in os.environ:
    _worker(*sys.argv[1:])
