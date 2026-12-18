from __future__ import annotations

import threading
import unittest
import warnings
from unittest.mock import patch

import iruka_vfs
from iruka_vfs import build_workspace_seed, create_workspace
from iruka_vfs.sqlalchemy_models import VFSWorkspace
from tests import test_ephemeral_local_flow as _harness


class ConvergedApiTestBase(unittest.TestCase):
    """Reuses the ephemeral-local harness without re-running its tests."""

    def setUp(self) -> None:
        _harness.EphemeralLocalFlowTest.setUp(self)
        self._handles: list = []

    def tearDown(self) -> None:
        # Leave nothing queued for the shared background checkpoint worker,
        # which outlives this test and would otherwise run during later ones.
        for handle in self._handles:
            handle.flush()
        _harness.EphemeralLocalFlowTest.tearDown(self)

    def _handle(self, workspace_id: int, files: dict[str, str] | None = None):
        workspace = VFSWorkspace(
            id=workspace_id,
            tenant_id="test-tenant",
            runtime_key=f"runtime:converged-{workspace_id}",
            metadata_json={},
        )
        seed = build_workspace_seed(
            runtime_key=f"runtime:converged-{workspace_id}",
            tenant_id="test-tenant",
            workspace_files=files if files is not None else {"/workspace/files/demo.txt": "line1\nline2\nline3\nline4\n"},
        )
        handle = create_workspace(workspace=workspace, tenant_id="test-tenant", workspace_seed=seed)
        self._handles.append(handle)
        return handle

    def _mode(self, db, handle) -> str:
        return self.access_mode.get_workspace_access_mode(
            db,
            handle.workspace,
            workspace_seed=handle.workspace_seed,
            tenant_id="test-tenant",
        )


class RunTest(ConvergedApiTestBase):
    def test_run_works_from_host_mode_and_restores_host(self) -> None:
        handle = self._handle(901)
        with self.SessionLocal() as db:
            result = handle.run(db, "cat /workspace/files/demo.txt")
            self.assertEqual(result["exit_code"], 0)
            self.assertEqual(result["stdout"], "line1\nline2\nline3\nline4")
            self.assertEqual(self._mode(db, handle), "host")

    def test_run_restores_host_even_when_entered_in_agent_mode(self) -> None:
        handle = self._handle(902)
        with self.SessionLocal() as db:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                handle.enter_agent_mode(db)
            handle.run(db, "pwd")
            self.assertEqual(self._mode(db, handle), "host")

    def test_run_restores_host_when_action_raises(self) -> None:
        handle = self._handle(903)
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
            from iruka_vfs import service

            with patch.object(service, "run_virtual_bash", side_effect=RuntimeError("boom")):
                with self.assertRaisesRegex(RuntimeError, "boom"):
                    handle.run(db, "pwd")
            self.assertEqual(self._mode(db, handle), "host")

    def test_action_error_wins_and_carries_recovery_note(self) -> None:
        handle = self._handle(904)
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
            from iruka_vfs import service

            real_set_mode = service.set_workspace_access_mode

            def flaky_set_mode(*args, **kwargs):
                if kwargs.get("mode") == "host":
                    raise TimeoutError("lock busy")
                return real_set_mode(*args, **kwargs)

            with patch.object(service, "run_virtual_bash", side_effect=RuntimeError("boom")), patch.object(
                service, "set_workspace_access_mode", side_effect=flaky_set_mode
            ), self.assertLogs("iruka_vfs.sdk.workspace_handle", level="ERROR"):
                with self.assertRaises(RuntimeError) as ctx:
                    handle.run(db, "pwd")
            notes = "\n".join(getattr(ctx.exception, "__notes__", []))
            self.assertIn("workspace mode recovery failed", notes)
            self.assertIn("TimeoutError: lock busy", notes)

    def test_successful_action_with_failed_recovery_raises_recovery_error(self) -> None:
        handle = self._handle(905)
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
            from iruka_vfs import service

            real_set_mode = service.set_workspace_access_mode

            def flaky_set_mode(*args, **kwargs):
                if kwargs.get("mode") == "host":
                    raise TimeoutError("lock busy")
                return real_set_mode(*args, **kwargs)

            with patch.object(service, "set_workspace_access_mode", side_effect=flaky_set_mode), self.assertLogs(
                "iruka_vfs.sdk.workspace_handle", level="ERROR"
            ):
                with self.assertRaises(TimeoutError) as ctx:
                    handle.run(db, "pwd")
            self.assertIn("succeeded but post-condition failed", "\n".join(ctx.exception.__notes__))

    def test_failed_command_is_logged(self) -> None:
        handle = self._handle(906)
        with self.SessionLocal() as db:
            with self.assertLogs("iruka_vfs.integrations.agent.shell", level="ERROR") as logs:
                result = handle.run(db, "cat /workspace/files/missing.txt")
            self.assertNotEqual(result["exit_code"], 0)
            self.assertIn("virtual bash command failed", logs.output[0])
            self.assertIn("missing.txt", logs.output[0])


class AgentSessionTest(ConvergedApiTestBase):
    def test_session_switches_mode_once_and_restores_host(self) -> None:
        handle = self._handle(961)
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
            from iruka_vfs import service

            real_set_mode = service.set_workspace_access_mode
            switches: list[tuple[str, bool]] = []

            def recording_set_mode(*args, **kwargs):
                switches.append((kwargs["mode"], kwargs["flush"]))
                return real_set_mode(*args, **kwargs)

            with patch.object(service, "set_workspace_access_mode", side_effect=recording_set_mode):
                with handle.agent_session(db) as shell:
                    self.assertEqual(self._mode(db, handle), "agent")
                    shell.run("edit /workspace/files/demo.txt --find line1 --replace LINE1")
                    shell.run("edit /workspace/files/demo.txt --find line2 --replace LINE2")
                    result = shell.run("sed -n '1,2p' /workspace/files/demo.txt")
                    self.assertEqual(self._mode(db, handle), "agent")
            self.assertEqual(result["stdout"], "LINE1\nLINE2")
            self.assertEqual(switches, [("agent", True), ("host", True)])
            self.assertEqual(self._mode(db, handle), "host")
            self.assertEqual(handle.read_file(db, "/workspace/files/demo.txt"), "LINE1\nLINE2\nline3\nline4\n")

    def test_session_restores_host_when_body_raises(self) -> None:
        handle = self._handle(962)
        with self.SessionLocal() as db:
            with self.assertRaisesRegex(RuntimeError, "boom"):
                with handle.agent_session(db) as shell:
                    shell.run("pwd")
                    raise RuntimeError("boom")
            self.assertEqual(self._mode(db, handle), "host")
            handle.write(db, "/workspace/after.txt", "host can write again")

    def test_shell_is_unusable_after_the_session_ends(self) -> None:
        handle = self._handle(963)
        with self.SessionLocal() as db:
            with handle.agent_session(db) as shell:
                pass
            with self.assertRaisesRegex(RuntimeError, "agent session is closed"):
                shell.run("pwd")

    def test_shell_run_accepts_a_per_command_db_session(self) -> None:
        handle = self._handle(964)
        with self.SessionLocal() as db:
            with handle.agent_session(db) as shell:
                with self.SessionLocal() as other_db:
                    result = shell.run("cat /workspace/files/demo.txt", db=other_db)
            self.assertEqual(result["exit_code"], 0)
            self.assertEqual(self._mode(db, handle), "host")

    def test_host_write_inside_session_ends_agent_mode(self) -> None:
        handle = self._handle(965)
        with self.SessionLocal() as db:
            with handle.agent_session(db) as shell:
                handle.write(db, "/workspace/n.md", "n")
                with self.assertRaises(PermissionError):
                    shell.run("pwd")
            self.assertEqual(self._mode(db, handle), "host")


class AppendTest(ConvergedApiTestBase):
    def test_append_creates_then_extends_a_file(self) -> None:
        handle = self._handle(971)
        with self.SessionLocal() as db:
            first = handle.append(db, "/workspace/meeting/transcript.md", "[00:01] A: 你好\n")
            self.assertEqual(
                first,
                {
                    "operation": "host_append",
                    "path": "/workspace/meeting/transcript.md",
                    "version": 1,
                    "created": True,
                    "bytes_appended": len("[00:01] A: 你好\n".encode("utf-8")),
                },
            )
            second = handle.append(db, "/workspace/meeting/transcript.md", "[00:02] B: hi\n")
            self.assertFalse(second["created"])
            self.assertEqual(second["version"], 2)
            self.assertEqual(
                handle.read_file(db, "/workspace/meeting/transcript.md"),
                "[00:01] A: 你好\n[00:02] B: hi\n",
            )
            self.assertEqual(self._mode(db, handle), "host")

    def test_append_works_while_an_agent_session_is_open(self) -> None:
        handle = self._handle(972)
        with self.SessionLocal() as db:
            with handle.agent_session(db) as shell:
                handle.append(db, "/workspace/meeting/transcript.md", "line a\n")
                self.assertEqual(self._mode(db, handle), "agent")
                self.assertEqual(shell.run("cat /workspace/meeting/transcript.md")["stdout"], "line a")
                shell.run("edit /workspace/meeting/transcript.md --find 'line a' --replace 'LINE A'")
                handle.append(db, "/workspace/meeting/transcript.md", "line b\n")
                self.assertEqual(shell.run("tail -n 1 /workspace/meeting/transcript.md")["stdout"], "line b")
            self.assertEqual(handle.read_file(db, "/workspace/meeting/transcript.md"), "LINE A\nline b\n")
            self.assertEqual(self._mode(db, handle), "host")

    def test_append_from_another_thread_during_an_agent_session(self) -> None:
        handle = self._handle(973)
        errors: list[BaseException] = []

        def feed() -> None:
            try:
                with self.SessionLocal() as other_db:
                    for index in range(20):
                        handle.append(other_db, "/workspace/meeting/transcript.md", f"utterance {index}\n")
            except BaseException as exc:  # pragma: no cover - reported below
                errors.append(exc)

        with self.SessionLocal() as db:
            with handle.agent_session(db) as shell:
                feeder = threading.Thread(target=feed)
                feeder.start()
                for _ in range(20):
                    self.assertEqual(shell.run("ls /workspace")["exit_code"], 0)
                feeder.join(timeout=10)
                self.assertFalse(feeder.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(
                handle.read_file(db, "/workspace/meeting/transcript.md"),
                "".join(f"utterance {index}\n" for index in range(20)),
            )

    def test_concurrent_appends_lose_nothing(self) -> None:
        handle = self._handle(974)
        with self.SessionLocal() as db:
            handle.append(db, "/workspace/log.txt", "")
        errors: list[BaseException] = []

        def feed(worker: int) -> None:
            try:
                with self.SessionLocal() as other_db:
                    for index in range(50):
                        handle.append(other_db, "/workspace/log.txt", f"{worker}:{index}\n")
            except BaseException as exc:  # pragma: no cover - reported below
                errors.append(exc)

        threads = [threading.Thread(target=feed, args=(worker,)) for worker in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertEqual(errors, [])
        with self.SessionLocal() as db:
            lines = handle.read_file(db, "/workspace/log.txt").splitlines()
        self.assertEqual(sorted(lines), sorted(f"{worker}:{index}" for worker in range(4) for index in range(50)))
        for worker in range(4):
            own = [line for line in lines if line.startswith(f"{worker}:")]
            self.assertEqual(own, [f"{worker}:{index}" for index in range(50)])

    def test_append_rejects_bad_targets(self) -> None:
        handle = self._handle(975)
        with self.SessionLocal() as db:
            with self.assertRaises(PermissionError):
                handle.append(db, "/etc/passwd", "x")
            with self.assertRaises(IsADirectoryError):
                handle.append(db, "/workspace/files", "x")
            with self.assertRaises(ValueError):
                handle.append(db, "/workspace/../escape.txt", "x")

    def test_appended_content_is_checkpointed(self) -> None:
        handle = self._handle(976)
        with self.SessionLocal() as db:
            handle.append(db, "/workspace/meeting/transcript.md", "one\n")
            handle.append(db, "/workspace/meeting/transcript.md", "two\n")
            self.assertTrue(handle.flush())
            repositories = self.dependency_resolution.resolve_vfs_repositories()
            stored = [
                node.content_text
                for node in repositories.node.list_workspace_nodes(db, 976, "test-tenant")
                if node.name == "transcript.md"
            ]
            self.assertEqual(stored, ["one\ntwo\n"])


class TailTest(ConvergedApiTestBase):
    def test_tail_prints_last_lines(self) -> None:
        handle = self._handle(981)
        with self.SessionLocal() as db:
            self.assertEqual(handle.run(db, "tail -n 2 /workspace/files/demo.txt")["stdout"], "line3\nline4")
            self.assertEqual(handle.run(db, "tail -1 /workspace/files/demo.txt")["stdout"], "line4")
            self.assertEqual(handle.run(db, "tail /workspace/files/demo.txt")["stdout"], "line1\nline2\nline3\nline4")
            self.assertEqual(handle.run(db, "tail -n 0 /workspace/files/demo.txt")["stdout"], "")
            self.assertEqual(handle.run(db, "cat /workspace/files/demo.txt | tail -n 1")["stdout"], "line4")

    def test_tail_reports_errors_under_its_own_name(self) -> None:
        handle = self._handle(982)
        with self.SessionLocal() as db:
            missing = handle.run(db, "tail -n 2 /workspace/files/nope.txt")
            self.assertEqual(missing["exit_code"], 1)
            self.assertIn("tail:", missing["stderr"])
            bad = handle.run(db, "tail -n x /workspace/files/demo.txt")
            self.assertEqual(bad["stderr"], "tail: invalid line count: x")

    def test_tail_counts_as_a_read(self) -> None:
        handle = self._handle(983)
        with self.SessionLocal() as db:
            result = handle.run(db, "tail -n 1 /workspace/files/demo.txt")
            self.assertEqual(result["artifacts"]["files"], ["/workspace/files/demo.txt"])


class CloseTest(ConvergedApiTestBase):
    def _repo_state(self):
        return self.dependency_resolution.resolve_vfs_repositories().workspace.state

    def _owned(self, rows, workspace_id: int) -> list:
        return [row for row in rows.values() if int(row.workspace_id) == workspace_id]

    def test_close_frees_everything_held_for_the_workspace(self) -> None:
        from iruka_vfs import runtime_state

        handle = self._handle(991)
        other = self._handle(992)
        with self.SessionLocal() as db:
            handle.write(db, "/workspace/notes/a.md", "a")
            with handle.agent_session(db) as shell:
                shell.run("cat /workspace/notes/a.md")
            other.write(db, "/workspace/notes/b.md", "b")
            _harness.EphemeralLocalFlowTest._wait_for_command_logs(self, 1)
            state = self._repo_state()
            self.assertTrue(self._owned(state.nodes, 991))

            payload = handle.close(db)

            self.assertEqual(payload["operation"], "close")
            self.assertTrue(payload["released"])
            self.assertGreater(payload["purged"]["nodes"], 0)
            self.assertEqual(payload["purged"]["sessions"], 1)
            self.assertEqual(self._owned(state.nodes, 991), [])
            self.assertEqual(self._owned(state.sessions, 991), [])
            self.assertEqual(state.command_logs, {})
            self.assertNotIn(("test-tenant", 991), state.workspaces)
            self.assertNotIn(("test-tenant", 991), runtime_state.runtime_seeds)
            self.assertFalse(any(":workspace:991" in key for key in runtime_state.local_workspace_mirrors))
            self.assertFalse(any(key[1] == 991 for key in runtime_state.local_workspace_indexes))
            self.assertFalse(any(":workspace:991" in key for key in runtime_state.local_workspace_locks))
            self.assertFalse(any(":workspace:991" in key for key in runtime_state.local_dirty_workspaces))

            self.assertEqual(other.read_file(db, "/workspace/notes/b.md"), "b")
            self.assertTrue(self._owned(state.nodes, 992))

    def test_closed_handle_refuses_further_use(self) -> None:
        handle = self._handle(993)
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
            handle.close(db)
            with self.assertRaisesRegex(RuntimeError, "is closed"):
                handle.read_file(db, "/workspace/files/demo.txt")
            with self.assertRaisesRegex(RuntimeError, "is closed"):
                handle.run(db, "pwd")
            self.assertTrue(handle.flush())
            again = handle.close(db)
            self.assertFalse(again["released"])

    def test_close_before_first_use_is_a_noop(self) -> None:
        handle = self._handle(994)
        with self.SessionLocal() as db:
            payload = handle.close(db)
            self.assertFalse(payload["released"])
            self.assertEqual(payload["purged"], {"nodes": 0, "sessions": 0, "command_logs": 0})

    def test_new_handle_after_close_starts_from_the_seed(self) -> None:
        handle = self._handle(995)
        with self.SessionLocal() as db:
            handle.write(db, "/workspace/files/demo.txt", "changed")
            handle.close(db)
            reopened = self._handle(995)
            self.assertEqual(reopened.read_file(db, "/workspace/files/demo.txt"), "line1\nline2\nline3\nline4\n")

    def test_logs_arriving_after_close_are_dropped(self) -> None:
        handle = self._handle(996)
        with self.SessionLocal() as db:
            handle.run(db, "pwd")
            _harness.EphemeralLocalFlowTest._wait_for_command_logs(self, 1)
            state = self._repo_state()
            (session_id,) = [int(session.id) for session in self._owned(state.sessions, 996)]
            handle.close(db)
            repositories = self.dependency_resolution.resolve_vfs_repositories()
            repositories.command_log.create_command_log(db, {"session_id": session_id, "raw_cmd": "late"})
            self.assertEqual(state.command_logs, {})

    def test_in_memory_command_log_keeps_only_the_newest_entries(self) -> None:
        from iruka_vfs import constants

        repositories = self.dependency_resolution.resolve_vfs_repositories()
        with self.SessionLocal() as db, patch.object(constants, "VFS_IN_MEMORY_COMMAND_LOG_MAX", 3):
            for index in range(5):
                repositories.command_log.create_command_log(db, {"session_id": 1, "raw_cmd": f"cmd {index}"})
        kept = [payload["raw_cmd"] for payload in repositories.command_log.state.command_logs.values()]
        self.assertEqual(kept, ["cmd 2", "cmd 3", "cmd 4"])


class SedRangeTest(ConvergedApiTestBase):
    def test_sed_prints_inclusive_range(self) -> None:
        handle = self._handle(911)
        with self.SessionLocal() as db:
            result = handle.run(db, "sed -n '2,3p' /workspace/files/demo.txt")
            self.assertEqual(result["exit_code"], 0)
            self.assertEqual(result["stdout"], "line2\nline3")

    def test_sed_clamps_end_and_returns_empty_past_eof(self) -> None:
        handle = self._handle(912)
        with self.SessionLocal() as db:
            self.assertEqual(handle.run(db, "sed -n '3,99p' /workspace/files/demo.txt")["stdout"], "line3\nline4")
            past = handle.run(db, "sed -n '10,12p' /workspace/files/demo.txt")
            self.assertEqual((past["exit_code"], past["stdout"]), (0, ""))

    def test_sed_rejects_other_forms(self) -> None:
        handle = self._handle(913)
        with self.SessionLocal() as db, self.assertLogs("iruka_vfs.integrations.agent.shell", level="ERROR"):
            for cmd, fragment in [
                ("sed -i 's/a/b/' /workspace/files/demo.txt", "unsupported usage"),
                ("sed -n '2p' /workspace/files/demo.txt", "unsupported expression"),
                ("sed -n '0,2p' /workspace/files/demo.txt", "must start at 1"),
                ("sed -n '3,2p' /workspace/files/demo.txt", "greater than or equal"),
            ]:
                with self.subTest(cmd=cmd):
                    result = handle.run(db, cmd)
                    self.assertEqual(result["exit_code"], 1)
                    self.assertIn(fragment, result["stderr"])
            missing = handle.run(db, "sed -n '1,2p' /workspace/files/nope.txt")
            self.assertEqual(missing["exit_code"], 1)

    def test_sed_is_listed_in_help(self) -> None:
        handle = self._handle(914)
        with self.SessionLocal() as db:
            result = handle.run(db, "help")
            self.assertIn("sed -n 'START,ENDp' <file>", result["stdout"])
            self.assertIn("sed", result["artifacts"]["supported_commands"])


class WriteEditTest(ConvergedApiTestBase):
    def test_write_creates_then_replaces(self) -> None:
        handle = self._handle(921)
        with self.SessionLocal() as db:
            created = handle.write(db, "notes/new.md", "first")
            self.assertEqual(
                created,
                {
                    "operation": "tool_write",
                    "path": "/workspace/notes/new.md",
                    "version": 1,
                    "created": True,
                    "bytes_written": 5,
                },
            )
            replaced = handle.write(db, "/workspace/notes/new.md", "second!")
            self.assertEqual((replaced["created"], replaced["version"], replaced["bytes_written"]), (False, 2, 7))
            self.assertEqual(handle.read_file(db, "/workspace/notes/new.md"), "second!")
            self.assertEqual(self._mode(db, handle), "host")

    def test_write_without_overwrite_refuses_existing_file(self) -> None:
        handle = self._handle(925)
        with self.SessionLocal() as db:
            created = handle.write(db, "/workspace/notes/new.md", "first", overwrite=False)
            self.assertTrue(created["created"])
            with self.assertRaisesRegex(FileExistsError, "/workspace/notes/new.md"):
                handle.write(db, "/workspace/notes/new.md", "second", overwrite=False)
            self.assertEqual(handle.read_file(db, "/workspace/notes/new.md"), "first")
            self.assertEqual(self._mode(db, handle), "host")

    def test_write_rejects_paths_outside_workspace(self) -> None:
        handle = self._handle(922)
        with self.SessionLocal() as db:
            with self.assertRaises(ValueError):
                handle.write(db, "/etc/passwd", "x")
            with self.assertRaises(ValueError):
                handle.write(db, "../escape.txt", "x")

    def test_edit_requires_unique_match_unless_replace_all(self) -> None:
        handle = self._handle(923, {"/workspace/files/demo.txt": "a b a\n"})
        with self.SessionLocal() as db:
            with self.assertRaisesRegex(ValueError, "matches multiple times"):
                handle.edit(db, "/workspace/files/demo.txt", "a", "z")
            with self.assertRaisesRegex(ValueError, "target text not found"):
                handle.edit(db, "/workspace/files/demo.txt", "missing", "z")
            with self.assertRaises(FileNotFoundError):
                handle.edit(db, "/workspace/files/absent.txt", "a", "z")
            self.assertEqual(handle.read_file(db, "/workspace/files/demo.txt"), "a b a\n")

            one = handle.edit(db, "/workspace/files/demo.txt", "b", "B")
            self.assertEqual(
                one,
                {"operation": "tool_edit", "path": "/workspace/files/demo.txt", "version": 2, "replacements": 1},
            )
            many = handle.edit(db, "/workspace/files/demo.txt", "a", "z", replace_all=True)
            self.assertEqual((many["replacements"], many["version"]), (2, 3))
            self.assertEqual(handle.read_file(db, "/workspace/files/demo.txt"), "z B z\n")

    def test_host_and_agent_edits_see_each_other_and_survive_flush(self) -> None:
        handle = self._handle(924, {"/workspace/files/demo.txt": "First draft line.\n"})
        with self.SessionLocal() as db:
            handle.write(db, "/workspace/notes/summary.md", "hello from host")
            handle.edit(db, "/workspace/files/demo.txt", "First", "Rewritten")
            self.assertEqual(handle.run(db, "cat /workspace/files/demo.txt")["stdout"], "Rewritten draft line.")
            handle.run(db, "edit /workspace/files/demo.txt --find draft --replace final")
            self.assertEqual(handle.read_file(db, "/workspace/files/demo.txt"), "Rewritten final line.\n")
            self.assertEqual(
                handle.read_directory(db, "/workspace"),
                {
                    "/workspace/files/demo.txt": "Rewritten final line.\n",
                    "/workspace/notes/summary.md": "hello from host",
                },
            )
            self.assertTrue(handle.flush())

        repositories = self.dependency_resolution.resolve_vfs_repositories()
        with self.SessionLocal() as db:
            persisted = {
                node.name: node.content_text
                for node in repositories.node.list_workspace_nodes(db, 924, "test-tenant")
                if node.node_type == "file"
            }
        self.assertEqual(persisted, {"demo.txt": "Rewritten final line.\n", "summary.md": "hello from host"})


class FileTreeTest(ConvergedApiTestBase):
    def test_file_tree_reflects_live_changes(self) -> None:
        handle = self._handle(931, {"/workspace/docs/a.md": "a", "/workspace/docs/sub/b.md": "b"})
        with self.SessionLocal() as db:
            tree = handle.file_tree(db, "/workspace/docs")
            self.assertEqual(
                tree,
                {
                    "path": "/workspace/docs",
                    "name": "docs",
                    "type": "dir",
                    "children": [
                        {
                            "path": "/workspace/docs/sub",
                            "name": "sub",
                            "type": "dir",
                            "children": [{"path": "/workspace/docs/sub/b.md", "name": "b.md", "type": "file"}],
                        },
                        {"path": "/workspace/docs/a.md", "name": "a.md", "type": "file"},
                    ],
                },
            )
            handle.run(db, "mv /workspace/docs/a.md /workspace/docs/sub/a.md")
            handle.write(db, "/workspace/docs/c.md", "c")
            root = handle.file_tree(db)
            self.assertEqual(root["path"], "/workspace")
            docs = next(child for child in root["children"] if child["name"] == "docs")
            self.assertEqual([child["name"] for child in docs["children"]], ["sub", "c.md"])
            sub = next(child for child in docs["children"] if child["name"] == "sub")
            self.assertEqual([child["name"] for child in sub["children"]], ["a.md", "b.md"])

    def test_file_tree_errors(self) -> None:
        handle = self._handle(932)
        with self.SessionLocal() as db:
            with self.assertRaises(PermissionError):
                handle.file_tree(db, "/etc")
            with self.assertRaises(FileNotFoundError):
                handle.file_tree(db, "/workspace/nope")
            self.assertEqual(
                handle.file_tree(db, "/workspace/files/demo.txt"),
                {"path": "/workspace/files/demo.txt", "name": "demo.txt", "type": "file"},
            )


class BulkBootstrapTest(ConvergedApiTestBase):
    SEED = {
        "/workspace/docs/brief.md": "# Brief\n",
        "/workspace/docs/deep/nested/spec.md": "spec",
        "notes/todo.txt": "- todo\n",
        "/workspace/top.txt": "top",
    }

    def test_bulk_bootstrap_matches_ensure(self) -> None:
        bulk = self._handle(951, dict(self.SEED))
        plain = self._handle(952, dict(self.SEED))
        with self.SessionLocal() as db:
            snapshot = bulk.bootstrap_snapshot(db, chunk_size=2)
            plain.ensure(db)
            self.assertEqual(snapshot["workspace_id"], 951)
            self.assertIn("spec.md", snapshot["tree"])
            self.assertEqual(bulk.file_tree(db), plain.file_tree(db))
            self.assertEqual(bulk.read_directory(db, "/workspace"), plain.read_directory(db, "/workspace"))
            bulk_meta = {k: v for k, v in bulk.workspace.metadata_json.items()}
            plain_meta = {k: v for k, v in plain.workspace.metadata_json.items()}
            self.assertEqual(bulk_meta, plain_meta)
            self.assertEqual(bulk.run(db, "pwd")["stdout"], "/workspace")
            self.assertEqual(bulk.run(db, "cat docs/deep/nested/spec.md")["stdout"], "spec")

    def test_bulk_bootstrap_uses_one_batch_per_level_and_chunk(self) -> None:
        handle = self._handle(953, dict(self.SEED))
        repositories = self.dependency_resolution.resolve_vfs_repositories()
        node_repository_type = type(repositories.node)
        real_create = node_repository_type.create_node
        batches: list[int] = []
        state = {"in_bulk": False, "stray_creates": 0}

        def counting_bulk(repo, db, *, tenant_key, workspace_id, payloads):
            batches.append(len(payloads))
            state["in_bulk"] = True
            try:
                return [real_create(repo, db, tenant_key=tenant_key, workspace_id=workspace_id, **item) for item in payloads]
            finally:
                state["in_bulk"] = False

        def watching_create(repo, db, **kwargs):
            if not state["in_bulk"]:
                state["stray_creates"] += 1
            return real_create(repo, db, **kwargs)

        with self.SessionLocal() as db, patch.object(node_repository_type, "bulk_create_nodes", new=counting_bulk), patch.object(
            node_repository_type, "create_node", new=watching_create
        ):
            handle.bootstrap_snapshot(db, include_tree=False)
        self.assertEqual(state["stray_creates"], 0)
        # levels: "/", "/workspace", {docs, notes, top.txt}, {brief.md, deep, todo.txt}, {nested}, {spec.md}
        self.assertEqual(batches, [1, 1, 3, 3, 1, 1])

    def test_bulk_bootstrap_on_existing_workspace_falls_back_to_ensure(self) -> None:
        handle = self._handle(954, dict(self.SEED))
        repositories = self.dependency_resolution.resolve_vfs_repositories()
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
            handle.write(db, "/workspace/top.txt", "changed")
            def fail_bulk(*args, **kwargs):
                raise AssertionError("bulk insert used on an existing workspace")

            with patch.object(type(repositories.node), "bulk_create_nodes", new=fail_bulk):
                handle.bootstrap_snapshot(db, include_tree=False)
            self.assertEqual(handle.read_file(db, "/workspace/top.txt"), "changed")

    def test_bulk_bootstrap_without_bulk_repository_method(self) -> None:
        handle = self._handle(955, dict(self.SEED))
        repositories = self.dependency_resolution.resolve_vfs_repositories()
        with self.SessionLocal() as db, patch.object(type(repositories.node), "bulk_create_nodes", new=None):
            handle.bootstrap_snapshot(db, include_tree=False)
            self.assertEqual(handle.read_file(db, "/workspace/notes/todo.txt"), "- todo\n")

    def test_bulk_bootstrap_rejects_file_used_as_directory(self) -> None:
        handle = self._handle(956, {"/workspace/a": "file", "/workspace/a/b.txt": "child"})
        with self.SessionLocal() as db:
            with self.assertRaisesRegex(ValueError, "exists as file"):
                handle.bootstrap_snapshot(db, include_tree=False)

    def test_sqlalchemy_bulk_create_nodes_assigns_ids_in_order(self) -> None:
        from iruka_vfs.dependencies import get_vfs_dependencies
        from iruka_vfs.sqlalchemy_repo import build_sqlalchemy_repositories

        repositories = build_sqlalchemy_repositories(get_vfs_dependencies())
        with self.SessionLocal() as db:
            db.add(VFSWorkspace(id=957, tenant_id="test-tenant", runtime_key="runtime:bulk-sql", metadata_json={}))
            db.flush()
            (root,) = repositories.node.bulk_create_nodes(
                db,
                tenant_key="test-tenant",
                workspace_id=957,
                payloads=[{"parent_id": None, "name": "", "node_type": "dir", "content_text": "", "version_no": 1}],
            )
            rows = repositories.node.bulk_create_nodes(
                db,
                tenant_key="test-tenant",
                workspace_id=957,
                payloads=[
                    {"parent_id": root.id, "name": name, "node_type": "file", "content_text": name.upper(), "version_no": 1}
                    for name in ["b", "a", "c"]
                ],
            )
            self.assertEqual([row.name for row in rows], ["b", "a", "c"])
            self.assertTrue(all(row.id is not None and row.parent_id == root.id for row in rows))
            self.assertEqual(len({row.id for row in rows}), 3)
            self.assertEqual(repositories.node.bulk_create_nodes(db, tenant_key="test-tenant", workspace_id=957, payloads=[]), [])
            db.rollback()


class DeprecationTest(ConvergedApiTestBase):
    def test_legacy_handle_methods_warn_but_keep_behaviour(self) -> None:
        handle = self._handle(941)
        with self.SessionLocal() as db:
            handle.enter_agent_mode(db)
            with self.assertWarnsRegex(DeprecationWarning, r"access_mode\(\) is deprecated"):
                self.assertEqual(handle.access_mode(db), "agent")
            handle.enter_host_mode(db)
            with self.assertWarnsRegex(DeprecationWarning, r"write_file\(\) is deprecated"):
                conflict = handle.write_file(db, "/workspace/files/demo.txt", "x")
            self.assertFalse(conflict.get("ok", False))
            with self.assertWarnsRegex(DeprecationWarning, r"tree\(\) is deprecated"):
                self.assertIn("demo.txt", handle.tree(db))

    def test_converged_methods_do_not_warn(self) -> None:
        handle = self._handle(942)
        with self.SessionLocal() as db, warnings.catch_warnings():
            warnings.filterwarnings("error", message=".*will be removed in 0.3.*", category=DeprecationWarning)
            handle.ensure(db, include_tree=False)
            handle.run(db, "pwd")
            handle.write(db, "/workspace/n.md", "n")
            handle.edit(db, "/workspace/n.md", "n", "m")
            handle.read_file(db, "/workspace/n.md")
            handle.read_directory(db, "/workspace")
            handle.file_tree(db)
            with handle.agent_session(db) as shell:
                shell.run("pwd")

    def test_explicit_mode_tier_does_not_warn(self) -> None:
        handle = self._handle(944)
        with self.SessionLocal() as db, warnings.catch_warnings():
            warnings.filterwarnings("error", message=".*will be removed in 0.3.*", category=DeprecationWarning)
            self.assertEqual(handle.enter_agent_mode(db), "agent")
            self.assertEqual(handle.bash(db, "pwd")["stdout"], "/workspace")
            self.assertEqual(handle.bash(db, "pwd")["exit_code"], 0)
            self.assertEqual(self._mode(db, handle), "agent")
            self.assertEqual(handle.enter_host_mode(db), "host")

    def test_legacy_aliases_warn(self) -> None:
        with self.assertWarnsRegex(DeprecationWarning, "VirtualWorkspaceHandle is deprecated"):
            self.assertIs(iruka_vfs.VirtualWorkspaceHandle, iruka_vfs.VirtualWorkspace)
        workspace = VFSWorkspace(id=943, tenant_id="test-tenant", runtime_key="runtime:alias", metadata_json={})
        with self.assertWarnsRegex(DeprecationWarning, r"create_workspace_handle\(\) is deprecated"):
            handle = iruka_vfs.create_workspace_handle(workspace=workspace)
        self.assertIsInstance(handle, iruka_vfs.VirtualWorkspace)
        self.assertNotIn("create_workspace_handle", iruka_vfs.__all__)
        self.assertNotIn("VirtualWorkspaceHandle", iruka_vfs.__all__)


if __name__ == "__main__":
    unittest.main()
