"""A returned durable command id names exactly one committed SQL log row."""
from __future__ import annotations

from dataclasses import replace
from unittest.mock import patch

from sqlalchemy import event, select
from sqlalchemy.orm import Session

from iruka_vfs import WorkspaceDurabilityError, configure_vfs_dependencies, constants
from iruka_vfs.integrations.agent import shell
from iruka_vfs.sqlalchemy_models import VFSShellCommand, VFSWorkspace
from tests.support import InMemoryRedis, without_background_checkpoints
from tests.test_durable_writes import DurableWorkspaceHarness


class CommandDurabilityTest(DurableWorkspaceHarness):
    def _logs(self):
        with self.harness.SessionLocal() as db:
            return list(db.scalars(select(VFSShellCommand).order_by(VFSShellCommand.id)))

    def _assert_log(self, result, command, *, agent=None):
        with self.harness.SessionLocal() as db:
            row = db.get(VFSShellCommand, result["command_id"])
            self.assertIsNotNone(row)
            self.assertGreater(row.id, 0)
            self.assertEqual((row.tenant_id, row.session_id), ("test-tenant", result["session_id"]))
            self.assertEqual((row.raw_cmd, row.exit_code), (command, result["exit_code"]))
            self.assertEqual((row.stdout_text, row.stderr_text), (result["stdout"], result["stderr"]))
            self.assertEqual(row.parsed_json.get("agent"), agent)
            self.assertEqual(row.artifacts_json["cwd"], result["cwd"])
            self.assertLessEqual(row.started_at, row.ended_at)

    def test_read_only_nonzero_and_chained_commands_are_logged_before_return(self):
        statements = ["pwd", "pwd", "cat missing", "echo one > note && cat note && false", "echo '"]
        with self.work.agent_session(self.db, agent="reviewer", guidance="compact") as runner:
            for command in statements:
                result = runner.run(command)
                self._assert_log(result, command, agent="reviewer")
        rows = self._logs()
        self.assertEqual([row.raw_cmd for row in rows], statements)
        self.assertEqual([row.exit_code for row in rows[:2]], [0, 0])
        self.assertTrue(all(row.exit_code != 0 for row in rows[2:]))
        self.assertEqual(len(rows[3].parsed_json["segments"]), 3)
        self.assertEqual(self._stored()["note"], "one\n")
        shell.ensure_async_log_worker.assert_not_called()
        shell.enqueue_virtual_command_log.assert_not_called()

    def _force_duplicate_id(self, command_id):
        def collide(_mapper, _connection, row):
            row.id = command_id

        event.listen(VFSShellCommand, "before_insert", collide)
        self.addCleanup(event.remove, VFSShellCommand, "before_insert", collide)

    def test_log_constraint_failure_rolls_back_files_history_agents_and_events(self):
        first = self.work.bash(self.db, "pwd")
        self._force_duplicate_id(first["command_id"])
        host = VFSWorkspace(tenant_id="test-tenant", runtime_key="draft", metadata_json={})
        self.db.add(host)
        with self.assertRaises(WorkspaceDurabilityError) as error:
            self.work.run(self.db, "cd files && echo two >> demo.txt", agent="reviewer")
        self.assertIs(error.exception.committed, False)
        self.assertIn(host, self.db.new)
        self.assertEqual([row.raw_cmd for row in self._logs()], ["pwd"])
        self.assertEqual(self._stored(), {"demo.txt": "seed"})
        self.assertEqual(len(self.work.history(self.db, "files/demo.txt")), 1)
        self.assertEqual(self.work.read_changes(self.db), [])
        self.assertNotIn("reviewer", self.store.load_workspace_mirror(self.ref).agents)

    def test_lost_sql_reply_does_not_repeat_the_command_during_recovery(self):
        commit = Session.commit

        def lost(own):
            commit(own)
            raise ConnectionError("commit reply lost")

        with patch.object(Session, "commit", lost):
            with self.assertRaises(WorkspaceDurabilityError) as error:
                self.work.run(self.db, "echo once >> files/demo.txt")
        self.assertIsNone(error.exception.committed)
        self.client.store.clear()
        self.assertEqual(self.work.read_file(self.db, "files/demo.txt"), "seedonce\n")
        self.assertEqual([row.raw_cmd for row in self._logs()], ["echo once >> files/demo.txt"])

    def test_publication_and_response_errors_leave_exactly_one_log_per_commit(self):
        command = "echo once >> files/demo.txt"
        with patch.object(self.store, "set_workspace_mirror", side_effect=ConnectionError("lost Redis")):
            with self.assertRaises(WorkspaceDurabilityError) as publication:
                self.work.run(self.db, command)
        self.assertIs(publication.exception.committed, True)
        self.assertEqual(self.work.read_file(self.db, "files/demo.txt"), "seedonce\n")
        with patch("iruka_vfs.tree_view.render_virtual_tree", side_effect=ConnectionError("lost result")):
            with self.assertRaises(WorkspaceDurabilityError) as response:
                self.work.run(self.db, "cat files/demo.txt")
        self.assertIs(response.exception.committed, True)
        written, read = self._logs()
        self.assertEqual(written.raw_cmd, command)
        self.assertEqual(read.stdout_text, "seedonce\n")

    def test_log_output_limits_and_nul_do_not_alter_the_response(self):
        text = "文" * 250
        with (
            patch.object(constants, "VFS_COMMAND_LOG_MAX_STDOUT_CHARS", 12),
            patch.object(constants, "VFS_COMMAND_LOG_MAX_ARTIFACT_CHARS", 128),
        ):
            result = self.work.run(self.db, f"echo {text}")
        self.assertEqual(result["stdout"], text)
        row, = self._logs()
        self.assertEqual(row.stdout_text, text[:12])
        self.assertTrue(row.artifacts_json["truncated"])
        self.assertNotIn(text, str(row.artifacts_json))
        self.assertEqual(row.artifacts_json["logging"]["stdout"], {
            "truncated": True, "original_length": 250, "stored_length": 12,
        })
        result = self.work.run(self.db, "find files -type f -print0")
        self.assertIn("\0", result["stdout"])
        self.assertEqual(self._logs()[-1].stdout_text, result["stdout"].replace("\0", "\u2400"))
        result = self.work.run(self.db, "echo hello\0world")
        self.assertEqual(result["stdout"], "hello\0world")
        row = self._logs()[-1]
        self.assertEqual(row.stdout_text, "hello\u2400world")
        self.assertEqual(row.raw_cmd, "echo hello\u2400world")
        self.assertEqual(row.parsed_json["segments"][0]["cmd"], row.raw_cmd)
        self.assertEqual(row.artifacts_json["results"][0]["cmd"], row.raw_cmd)

    def _background_workspace(self):
        configure_vfs_dependencies(replace(self.config, durability="background"))
        self.enterContext(without_background_checkpoints(self.harness.SessionLocal))
        return self.harness._workspace(self.db, 919, "seed")

    def test_background_returns_real_log_ids_before_checkpoint_and_never_logs_again(self):
        work = self._background_workspace()
        host = VFSWorkspace(tenant_id="test-tenant", runtime_key="draft", metadata_json={})
        self.db.add(host)
        commands = ["pwd", "pwd", "echo one >> files/demo.txt && cat files/demo.txt", "cat missing"]
        for command in commands:
            self._assert_log(work.bash(self.db, command), command)
        self.assertIn(host, self.db.new)
        self.assertTrue(work.flush(self.db))
        self.assertTrue(work.flush(self.db))
        self.assertEqual([row.raw_cmd for row in self._logs()], commands)
        shell.ensure_async_log_worker.assert_not_called()
        shell.enqueue_virtual_command_log.assert_not_called()

    def test_background_failed_log_leaves_only_the_previous_recoverable_edit(self):
        work = self._background_workspace()
        accepted = "echo one >> files/demo.txt"
        self._force_duplicate_id(work.bash(self.db, accepted)["command_id"])
        with self.assertRaises(WorkspaceDurabilityError) as error:
            work.bash(self.db, "echo two >> files/demo.txt")
        self.assertIs(error.exception.committed, False)
        self.client = InMemoryRedis()
        self.assertEqual(work.read_file(self.db, "files/demo.txt"), "seedone\n")
        self.assertTrue(work.flush(self.db))
        self.assertEqual([row.raw_cmd for row in self._logs()], [accepted])
        with self.harness.SessionLocal() as db:
            self.assertEqual(self.harness._files(db, 919), {"demo.txt": "seedone\n"})

    def test_log_retention_across_sessions_and_workspace_isolation(self):
        from iruka_vfs.sqlalchemy_models import VFSShellSession

        with patch.object(constants, "VFS_COMMAND_LOG_MAX_ENTRIES", 0):
            first = self.work.bash(self.db, "pwd")
            other = self.harness._workspace(self.db, 919, "other")
            kept = other.bash(self.db, "pwd")
            self.work.bash(self.db, "echo older")
        with self.harness.SessionLocal() as db:
            db.get(VFSShellSession, first["session_id"]).status = "closed"
            db.commit()
        self.client = InMemoryRedis()
        with patch.object(constants, "VFS_COMMAND_LOG_MAX_ENTRIES", 2):
            failed = self.work.bash(self.db, "cat missing")
            self.assertNotEqual(first["session_id"], failed["session_id"])
            self.assertEqual([r.raw_cmd for r in self._logs()], ["pwd", "echo older", "cat missing"])
            last = self.work.bash(self.db, "pwd")
            self.assertEqual([r.id for r in self._logs()], [r["command_id"] for r in (kept, failed, last)])

    def test_background_pruning_rolls_back_with_the_command(self):
        work = self._background_workspace()
        with patch.object(constants, "VFS_COMMAND_LOG_MAX_ENTRIES", 1):
            first = work.bash(self.db, "pwd")
            with patch.object(Session, "commit", side_effect=RuntimeError("rollback")):
                with self.assertRaises(WorkspaceDurabilityError):
                    work.bash(self.db, "echo lost > missing")
            self.assertEqual([r.id for r in self._logs()], [first["command_id"]])
            self.assertEqual(work.read_changes(self.db), [])
            last = work.bash(self.db, "echo kept > note")
            self.assertTrue(work.flush(self.db))
            self.assertEqual([r.id for r in self._logs()], [last["command_id"]])
