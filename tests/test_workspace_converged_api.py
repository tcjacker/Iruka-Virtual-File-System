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
            self.assertEqual(result["stdout"], "line1\nline2\nline3\nline4\n")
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
            self.assertEqual(result["stdout"], "LINE1\nLINE2\n")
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
                self.assertEqual(shell.run("cat /workspace/meeting/transcript.md")["stdout"], "line a\n")
                shell.run("edit /workspace/meeting/transcript.md --find 'line a' --replace 'LINE A'")
                handle.append(db, "/workspace/meeting/transcript.md", "line b\n")
                self.assertEqual(shell.run("tail -n 1 /workspace/meeting/transcript.md")["stdout"], "line b\n")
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


class RunLeavesNothingUnsavedTest(ConvergedApiTestBase):
    def test_run_saves_the_command_and_the_restored_mode_together(self) -> None:
        from iruka_vfs.service_ops.state import get_workspace_state_store
        from tests.support import without_background_checkpoints

        handle = self._handle(981)
        stack = without_background_checkpoints(self.SessionLocal)  # only run() itself may save
        self.addCleanup(stack.close)
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
            self.assertEqual(handle.run(db, "echo saved > /workspace/files/new.txt")["exit_code"], 0)
            state = get_workspace_state_store().peek_workspace(981, tenant_key="test-tenant")
            self.assertFalse(state.dirty)
            self.assertEqual(state.workspace_metadata["virtual_access_mode"], "host")
            repositories = self.dependency_resolution.resolve_vfs_repositories()
            stored = {
                node.name: node.content_text
                for node in repositories.node.list_workspace_nodes(db, 981, "test-tenant")
                if node.node_type == "file"
            }
            self.assertEqual(stored.get("new.txt"), "saved\n")

    def test_agent_session_saves_host_writes_before_the_agent_starts(self) -> None:
        from tests.support import without_background_checkpoints

        handle = self._handle(982)
        stack = without_background_checkpoints(self.SessionLocal)
        self.addCleanup(stack.close)
        with self.SessionLocal() as db:
            handle.write(db, "/workspace/files/host.txt", "from host")
            repositories = self.dependency_resolution.resolve_vfs_repositories()

            def stored() -> dict[str, str]:
                return {
                    node.name: node.content_text
                    for node in repositories.node.list_workspace_nodes(db, 982, "test-tenant")
                    if node.node_type == "file"
                }

            self.assertNotIn("host.txt", stored())
            with handle.agent_session(db) as shell:
                self.assertEqual(stored().get("host.txt"), "from host")
                shell.run("echo agent > /workspace/files/agent.txt")
            self.assertEqual(stored().get("agent.txt"), "agent\n")


class TailTest(ConvergedApiTestBase):
    def test_tail_prints_last_lines(self) -> None:
        handle = self._handle(981)
        with self.SessionLocal() as db:
            self.assertEqual(handle.run(db, "tail -n 2 /workspace/files/demo.txt")["stdout"], "line3\nline4\n")
            self.assertEqual(handle.run(db, "tail -1 /workspace/files/demo.txt")["stdout"], "line4\n")
            self.assertEqual(handle.run(db, "tail /workspace/files/demo.txt")["stdout"], "line1\nline2\nline3\nline4\n")
            self.assertEqual(handle.run(db, "tail -n 0 /workspace/files/demo.txt")["stdout"], "")
            self.assertEqual(handle.run(db, "cat /workspace/files/demo.txt | tail -n 1")["stdout"], "line4\n")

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


class LimitsTest(ConvergedApiTestBase):
    def test_compact_guidance_leaves_the_tree_out(self) -> None:
        files = {f"/workspace/d{index % 5}/f{index}.md": "x\n" for index in range(40)}
        handle = self._handle(1001, files)
        with self.SessionLocal() as db:
            full = handle.run(db, "pwd")
            compact = handle.run(db, "pwd", guidance="compact")
            self.assertEqual(compact["stdout"], "/workspace")
            self.assertEqual(compact["exit_code"], 0)
            for key in ("workspace_outline", "workspace_bootstrap", "unique_filename_index", "path_shortcuts"):
                self.assertIn(key, full)
                self.assertNotIn(key, compact)
                self.assertNotIn(key, compact["artifacts"])
            for key in ("task_guidance", "verification_hint", "modified_paths", "cwd", "session_id"):
                self.assertIn(key, compact)
            self.assertLess(len(repr(compact)) * 5, len(repr(full)))

    def test_compact_guidance_still_tracks_modified_paths(self) -> None:
        handle = self._handle(1002)
        with self.SessionLocal() as db:
            result = handle.run(db, "echo hi >> /workspace/files/demo.txt", guidance="compact")
            self.assertEqual(result["modified_paths"], ["/workspace/files/demo.txt"])

    def test_agent_session_guidance_default_and_override(self) -> None:
        handle = self._handle(1003)
        with self.SessionLocal() as db:
            with handle.agent_session(db, guidance="compact") as shell:
                self.assertNotIn("workspace_outline", shell.run("pwd"))
                self.assertIn("workspace_outline", shell.run("pwd", guidance="full"))
            with self.assertRaisesRegex(ValueError, "unsupported guidance mode"):
                handle.run(db, "pwd", guidance="tiny")
            self.assertEqual(self._mode(db, handle), "host")

    def test_outline_is_cut_at_the_entry_limit(self) -> None:
        from iruka_vfs import constants

        files = {f"/workspace/d{index % 5}/f{index}.md": "x\n" for index in range(40)}
        handle = self._handle(1004, files)
        with self.SessionLocal() as db, patch.object(constants, "VFS_OUTLINE_MAX_ENTRIES", 6):
            outline = handle.run(db, "pwd")["workspace_outline"].splitlines()
        self.assertEqual(len(outline), 8)
        self.assertEqual(outline[0], "/")
        self.assertEqual(outline[-1], "... (outline limited to 6 entries; use ls or find to see the rest)")

    def test_small_outline_is_not_marked_as_cut(self) -> None:
        handle = self._handle(1005)
        with self.SessionLocal() as db:
            self.assertNotIn("outline limited", handle.run(db, "pwd")["workspace_outline"])

    def test_command_output_is_capped(self) -> None:
        from iruka_vfs import constants

        handle = self._handle(1006, {"/workspace/big.txt": "0123456789" * 30})
        with self.SessionLocal() as db, patch.object(constants, "VFS_COMMAND_MAX_OUTPUT_CHARS", 50):
            result = handle.run(db, "cat /workspace/big.txt")
            self.assertEqual(result["exit_code"], 0)
            self.assertTrue(result["stdout"].startswith("0123456789" * 5 + "\n[output truncated: showing the first 50 of 300"))
            self.assertEqual(
                result["artifacts"]["output_truncated"],
                {"stdout": {"total_chars": 300, "returned_chars": 50}},
            )
            piped = handle.run(db, "cat /workspace/big.txt | wc -l")
            self.assertNotIn("output_truncated", piped["artifacts"])

    def test_file_size_limit_applies_to_host_and_agent_writes(self) -> None:
        from iruka_vfs import constants
        from iruka_vfs.limits import WorkspaceLimitError

        handle = self._handle(1007)
        with self.SessionLocal() as db, patch.object(constants, "VFS_MAX_FILE_BYTES", 64):
            with self.assertRaisesRegex(WorkspaceLimitError, "file too large"):
                handle.write(db, "/workspace/new.txt", "x" * 65)
            with self.assertRaises(FileNotFoundError):
                handle.read_file(db, "/workspace/new.txt")
            with self.assertRaisesRegex(WorkspaceLimitError, "file too large"):
                handle.write(db, "/workspace/files/demo.txt", "汉" * 22)
            handle.append(db, "/workspace/log.txt", "x" * 60)
            with self.assertRaisesRegex(WorkspaceLimitError, "file too large"):
                handle.append(db, "/workspace/log.txt", "y" * 5)
            self.assertEqual(handle.read_file(db, "/workspace/log.txt"), "x" * 60)

            result = handle.run(db, f"echo {'z' * 80} > /workspace/agent.txt; echo after")
            self.assertEqual(result["exit_code"], 0)
            self.assertIn("file too large", result["stderr"])
            self.assertEqual(result["stdout"], "after")
            grow = handle.run(db, "cat /workspace/log.txt >> /workspace/log.txt")
            self.assertEqual(grow["exit_code"], 1)
            self.assertIn("limit is 64 bytes", grow["stderr"])
            self.assertEqual(handle.read_file(db, "/workspace/log.txt"), "x" * 60)
            self.assertEqual(self._mode(db, handle), "host")

    def test_nested_repetition_patterns_are_rejected_quickly(self) -> None:
        import time

        handle = self._handle(1008, {"/workspace/a.txt": "a" * 40 + "!\n"})
        with self.SessionLocal() as db:
            started = time.perf_counter()
            for command in ("rg '(a+)+$' /workspace/a.txt", "grep -c '(a*)*b' /workspace/a.txt", "rg '(.*a){20}x' /workspace"):
                with self.subTest(command=command):
                    result = handle.run(db, command)
                    self.assertEqual(result["exit_code"], 1)
                    self.assertIn("search pattern rejected", result["stderr"])
                    self.assertIn("limit_error", result["artifacts"])
            self.assertLess(time.perf_counter() - started, 1.0)

    def test_ordinary_patterns_still_work(self) -> None:
        handle = self._handle(1009, {"/workspace/a.txt": "foo bar 2024\nbaz\nfoofoo\n[x]\n"})
        with self.SessionLocal() as db:
            for pattern, expected in [
                ("fo+", "2"),
                ("(foo|baz)+", "3"),
                ("[0-9]{2,4}", "1"),
                ("^b.*z$", "1"),
                ("(foo){2}", "1"),
                ("[x", "1"),
            ]:
                with self.subTest(pattern=pattern):
                    result = handle.run(db, f"grep -c '{pattern}' /workspace/a.txt")
                    self.assertEqual(result["stdout"].split(":")[-1], expected, result)

    def test_overlong_pattern_is_rejected(self) -> None:
        handle = self._handle(1010)
        with self.SessionLocal() as db:
            result = handle.run(db, f"rg '{'a' * 600}' /workspace")
            self.assertEqual(result["exit_code"], 1)
            self.assertIn("search pattern too long", result["stderr"])

    def test_search_stops_at_the_time_budget(self) -> None:
        from iruka_vfs import constants

        handle = self._handle(1011, {"/workspace/a.txt": "line\n" * 50})
        with self.SessionLocal() as db, patch.object(constants, "VFS_SEARCH_TIME_BUDGET_SECONDS", 1e-9):
            result = handle.run(db, "rg line /workspace/a.txt")
            self.assertEqual(result["exit_code"], 1)
            self.assertIn("search stopped", result["stderr"])
        with self.SessionLocal() as db:
            self.assertEqual(handle.run(db, "rg -c line /workspace/a.txt")["exit_code"], 0)

    def test_failed_command_log_does_not_carry_the_whole_command(self) -> None:
        from iruka_vfs import constants

        handle = self._handle(1012)
        secret = "TOP-SECRET-TRANSCRIPT-LINE"
        command = f"cat /workspace/{'p' * 120}/{secret}"
        with self.SessionLocal() as db, patch.object(constants, "VFS_FAILURE_LOG_MAX_CHARS", 60):
            with self.assertLogs("iruka_vfs.integrations.agent.shell", level="ERROR") as captured:
                result = handle.run(db, command)
        self.assertEqual(result["exit_code"], 1)
        joined = "\n".join(captured.output)
        self.assertIn("virtual bash command failed", joined)
        self.assertIn("more chars]", joined)
        self.assertNotIn(secret, joined)

    def test_checkpoint_failures_are_logged(self) -> None:
        from iruka_vfs.service_ops.state import get_workspace_state_store

        handle = self._handle(1013)
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
            workspace_ref = get_workspace_state_store().workspace_ref(workspace_id=1013, tenant_key="test-tenant")
            with self.assertLogs("iruka_vfs.mirror.checkpoint", level="WARNING") as captured:
                dead = False
                for _ in range(10):
                    dead, _count = self.checkpoint._record_checkpoint_failure(
                        workspace_ref,
                        reason="unit-test",
                        error_payload={"error_message": "database is gone"},
                    )
                    if dead:
                        break
            self.assertTrue(dead)
            self.checkpoint._clear_checkpoint_failure_state(workspace_ref)
        levels = [record.levelname for record in captured.records]
        self.assertEqual(levels[-1], "ERROR")
        self.assertIn("WARNING", levels)
        self.assertIn("workspace_id=1013", captured.output[0])
        self.assertIn("database is gone", captured.output[0])
        self.assertIn("dead-lettered", captured.output[-1])


class RedirectNewlineTest(ConvergedApiTestBase):
    """A redirect writes what a shell would: the command's lines, each ended by a newline."""

    def test_echo_appends_lines_not_fragments(self) -> None:
        handle = self._handle(921)
        with self.SessionLocal() as db:
            with handle.agent_session(db, guidance="compact") as shell:
                for command in (
                    "echo first > /workspace/files/out-log.txt",
                    "echo second >> /workspace/files/out-log.txt",
                    "echo >> /workspace/files/out-log.txt",
                    "echo -n no newline >> /workspace/files/out-log.txt",
                ):
                    self.assertEqual(shell.run(command)["exit_code"], 0, command)
                # What is shown for a command still has no trailing newline.
                self.assertEqual(shell.run("echo shown")["stdout"], "shown")
                self.assertEqual(shell.run("cat /workspace/files/out-log.txt | wc -l")["stdout"].split()[0], "3")
            self.assertEqual(handle.read_file(db, "/workspace/files/out-log.txt"), "first\nsecond\n\nno newline")

    def test_line_output_gets_its_newline_and_file_content_is_copied_as_it_is(self) -> None:
        handle = self._handle(922)
        with self.SessionLocal() as db:
            handle.write(db, "/workspace/files/open.txt", "no newline at the end")
            with handle.agent_session(db, guidance="compact") as shell:
                for command in (
                    "sed -n '1,1p' /workspace/files/demo.txt > /workspace/files/out-lines.txt",
                    "sed -n '3,3p' /workspace/files/demo.txt >> /workspace/files/out-lines.txt",
                    "cat /workspace/files/open.txt > /workspace/files/out-copy.txt",
                    "cat <<'EOF' > /workspace/files/out-doc.txt\nalpha\nbeta\nEOF",
                ):
                    self.assertEqual(shell.run(command)["exit_code"], 0, command)
            self.assertEqual(handle.read_file(db, "/workspace/files/out-lines.txt"), "line1\nline3\n")
            self.assertEqual(handle.read_file(db, "/workspace/files/out-copy.txt"), "no newline at the end")
            self.assertEqual(handle.read_file(db, "/workspace/files/out-doc.txt"), "alpha\nbeta\n")


class PipeLineCountTest(ConvergedApiTestBase):
    """A command reading from a pipe gets whole lines, so counts are right."""

    FILES = {
        "/workspace/src/app.py": "# TODO one\nx = 1\n# TODO two\n",
        "/workspace/src/db.py": "# TODO three\n",
        "/workspace/src/clean.py": "y = 2\n",
    }

    def test_wc_counts_every_line_of_a_piped_search(self) -> None:
        handle = self._handle(1501, self.FILES)
        with self.SessionLocal() as db:
            with handle.agent_session(db) as shell:
                self.assertEqual(shell.run("grep -n TODO /workspace/src/app.py | wc -l")["stdout"], "2")
                self.assertEqual(shell.run("grep -n TODO /workspace/src/db.py | wc -l")["stdout"], "1")
                self.assertEqual(shell.run("cat /workspace/src/app.py | wc -l")["stdout"], "3")
                self.assertEqual(shell.run("ls /workspace/src | wc -l")["stdout"], "3")
                self.assertEqual(shell.run("echo one | wc -l")["stdout"], "1")
                self.assertEqual(shell.run("echo -n one | wc -l")["stdout"], "0")
                found = shell.run("find /workspace/src -type f -exec grep -n TODO {} \\; | wc -l")
                self.assertEqual((found["exit_code"], found["stdout"]), (0, "3"))

    def test_other_pipe_readers_are_unchanged(self) -> None:
        handle = self._handle(1502, self.FILES)
        with self.SessionLocal() as db:
            with handle.agent_session(db) as shell:
                self.assertEqual(shell.run("ls /workspace/src | sort | tail -n 1")["stdout"], "db.py\n")
                self.assertEqual(
                    shell.run("grep -n TODO /workspace/src/app.py | head -n 1")["stdout"],
                    "/workspace/src/app.py:1:# TODO one\n",
                )
                counted = shell.run("find /workspace/src -name 'app.py' | xargs grep -c TODO")
                self.assertEqual((counted["exit_code"], counted["stdout"]), (0, "2"))
                shell.run("ls /workspace/src | sort > /workspace/names.txt")
            self.assertEqual(handle.read_file(db, "/workspace/names.txt"), "app.py\nclean.py\ndb.py\n")


class FindExecErrorTest(ConvergedApiTestBase):
    def test_an_error_inside_exec_is_reported_and_no_match_is_not(self) -> None:
        handle = self._handle(1503, PipeLineCountTest.FILES)
        with self.SessionLocal() as db:
            with handle.agent_session(db) as shell:
                with self.assertLogs("iruka_vfs", level="ERROR"):
                    wrong = shell.run("find /workspace/src -type f -exec grep -n -P TODO {} \\;")
                self.assertEqual(wrong["exit_code"], 1)
                self.assertIn("grep: unsupported option: -P", wrong["stderr"])
                with self.assertLogs("iruka_vfs", level="ERROR"):
                    piped = shell.run("find /workspace/src -type f -exec grep -n -P TODO {} \\; | wc -l")
                self.assertEqual((piped["exit_code"], piped["stdout"]), (1, ""))

                none = shell.run("find /workspace/src -type f -exec grep -l NOPE {} \\;")
                self.assertEqual((none["exit_code"], none["stdout"], none["stderr"]), (0, "", ""))
                some = shell.run("find /workspace/src -type f -exec grep -l TODO {} \\;")
                self.assertEqual(some["stdout"], "/workspace/src/app.py\n/workspace/src/db.py")


class HeredocContentTest(ConvergedApiTestBase):
    def test_a_file_with_backticks_and_dollar_parens_can_be_written(self) -> None:
        handle = self._handle(1504, {"/workspace/lib/retry.py": "old\n"})
        body = '"""Call ``func`` up to $(n) times."""\nok = a || b\n'
        with self.SessionLocal() as db:
            with handle.agent_session(db) as shell:
                written = shell.run(f"cat <<'EOF' >| /workspace/lib/retry.py\n{body}EOF")
                self.assertEqual((written["exit_code"], written["stderr"]), (0, ""))
            self.assertEqual(handle.read_file(db, "/workspace/lib/retry.py"), body)

    def test_commands_after_the_terminator_run_in_turn(self) -> None:
        handle = self._handle(1505, {"/workspace/a.md": "x\n"})
        with self.SessionLocal() as db:
            with handle.agent_session(db) as shell:
                result = shell.run(
                    "cat <<'EOF' > /workspace/b.md\nhello\nEOF\ncat /workspace/b.md\n"
                    "cat <<'EOF' >> /workspace/b.md\nagain\nEOF\nwc -l /workspace/b.md"
                )
                self.assertEqual((result["exit_code"], result["stderr"]), (0, ""))
                self.assertEqual(result["stdout"], "hello\n2 /workspace/b.md")
            self.assertEqual(handle.read_file(db, "/workspace/b.md"), "hello\nagain\n")


class CommonShellFormsTest(ConvergedApiTestBase):
    """Forms models reach for first: printf, find -maxdepth, grep/rg -i, grep -r."""

    FILES = {
        "/workspace/src/app.py": "# TODO one\nx = 1\n# todo two\n",
        "/workspace/src/util/text.py": "# Todo three\n",
        "/workspace/notes.md": "nothing here\n",
    }

    def test_printf_writes_exactly_what_the_format_says(self) -> None:
        handle = self._handle(1511, self.FILES)
        with self.SessionLocal() as db:
            with handle.agent_session(db) as shell:
                self.assertEqual(shell.run(r"printf '%s\n' one two three")["stdout"], "one\ntwo\nthree\n")
                self.assertEqual(shell.run(r"printf '%s\n' one two | wc -l")["stdout"], "2")
                self.assertEqual(shell.run(r"printf '%-4s|%03d|%.1f|%%\n' ab 5 2.5")["stdout"], "ab  |005|2.5|%\n")
                self.assertEqual(shell.run("printf plain extra")["stdout"], "plain")
                for command in (
                    r"printf '# Q1\nRevenue:\t%d%%\n' 12 > /workspace/out.md",
                    "printf 'no newline' >> /workspace/out.md",
                    r"printf '\nlast\n' >> /workspace/out.md",
                ):
                    self.assertEqual(shell.run(command)["exit_code"], 0, command)
            self.assertEqual(handle.read_file(db, "/workspace/out.md"), "# Q1\nRevenue:\t12%\nno newline\nlast\n")

    def test_printf_errors_are_reported(self) -> None:
        handle = self._handle(1512, self.FILES)
        with self.SessionLocal() as db:
            with handle.agent_session(db) as shell:
                for command, message in (
                    ("printf", "printf: missing format"),
                    ("printf '%x' 1", "printf: unsupported format: %x"),
                    ("printf '%d' abc", "printf: abc: not a number (for %d)"),
                ):
                    with self.assertLogs("iruka_vfs", level="ERROR"):
                        result = shell.run(command)
                    self.assertEqual(result["exit_code"], 1, command)
                    self.assertIn(message, result["stderr"])

    def test_find_maxdepth_limits_the_levels_below_the_root(self) -> None:
        handle = self._handle(1513, self.FILES)
        with self.SessionLocal() as db:
            with handle.agent_session(db) as shell:
                self.assertEqual(shell.run("find /workspace/src -maxdepth 0")["stdout"], "/workspace/src")
                self.assertEqual(
                    shell.run("find /workspace/src -maxdepth 1")["stdout"].splitlines(),
                    ["/workspace/src", "/workspace/src/app.py", "/workspace/src/util"],
                )
                self.assertEqual(
                    shell.run("find /workspace/src -maxdepth 1 -type f -name '*.py'")["stdout"], "/workspace/src/app.py"
                )
                self.assertEqual(
                    shell.run("find /workspace/src -type f -name '*.py'")["stdout"].splitlines(),
                    ["/workspace/src/app.py", "/workspace/src/util/text.py"],
                )
                counted = shell.run("find /workspace/src -maxdepth 1 -type f -exec grep -c TODO {} \\;")
                self.assertEqual((counted["exit_code"], counted["stdout"]), (0, "1"))
                with self.assertLogs("iruka_vfs", level="ERROR"):
                    bad = shell.run("find /workspace -maxdepth deep")
                self.assertIn("find: -maxdepth needs a number", bad["stderr"])

    def test_search_ignores_case_only_when_asked(self) -> None:
        handle = self._handle(1514, self.FILES)
        with self.SessionLocal() as db:
            with handle.agent_session(db) as shell:
                self.assertEqual(shell.run("grep -c TODO /workspace/src/app.py")["stdout"], "1")
                self.assertEqual(shell.run("grep -ic todo /workspace/src/app.py")["stdout"], "2")
                self.assertEqual(shell.run("grep -i -c 'TO+DO' /workspace/src/app.py")["stdout"], "2")
                self.assertEqual(
                    shell.run("rg -il todo /workspace/src")["stdout"].splitlines(),
                    ["/workspace/src/app.py", "/workspace/src/util/text.py"],
                )
                self.assertEqual(shell.run("rg -l todo /workspace/src")["stdout"], "/workspace/src/app.py")
                self.assertEqual(shell.run("cat /workspace/src/app.py | grep -i todo | wc -l")["stdout"], "2")
                self.assertEqual(shell.run("grep -iv todo /workspace/src/app.py")["stdout"], "/workspace/src/app.py:2:x = 1")

    def test_grep_accepts_the_recursive_flag_it_does_not_need(self) -> None:
        handle = self._handle(1515, self.FILES)
        with self.SessionLocal() as db:
            with handle.agent_session(db) as shell:
                plain = shell.run("grep -n TODO /workspace/src")["stdout"]
                self.assertEqual(shell.run("grep -rn TODO /workspace/src")["stdout"], plain)
                self.assertEqual(shell.run("grep -Rni todo /workspace/src | wc -l")["stdout"], "3")
                with self.assertLogs("iruka_vfs", level="ERROR"):
                    replace = shell.run("rg -r x TODO /workspace/src")
                self.assertIn("rg: unsupported option: -r", replace["stderr"])


class SedRangeTest(ConvergedApiTestBase):
    def test_sed_prints_inclusive_range(self) -> None:
        handle = self._handle(911)
        with self.SessionLocal() as db:
            result = handle.run(db, "sed -n '2,3p' /workspace/files/demo.txt")
            self.assertEqual(result["exit_code"], 0)
            self.assertEqual(result["stdout"], "line2\nline3\n")

    def test_sed_clamps_end_and_returns_empty_past_eof(self) -> None:
        handle = self._handle(912)
        with self.SessionLocal() as db:
            self.assertEqual(handle.run(db, "sed -n '3,99p' /workspace/files/demo.txt")["stdout"], "line3\nline4\n")
            past = handle.run(db, "sed -n '10,12p' /workspace/files/demo.txt")
            self.assertEqual((past["exit_code"], past["stdout"]), (0, ""))

    def test_sed_rejects_other_forms(self) -> None:
        handle = self._handle(913)
        with self.SessionLocal() as db, self.assertLogs("iruka_vfs.integrations.agent.shell", level="ERROR"):
            for cmd, fragment in [
                ("sed 'y/a/b/' /workspace/files/demo.txt", "unsupported sed command"),
                ("sed -z 's/a/b/' /workspace/files/demo.txt", "unsupported option: -z"),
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
            self.assertEqual(handle.run(db, "cat /workspace/files/demo.txt")["stdout"], "Rewritten draft line.\n")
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
            self.assertFalse(conflict["ok"])
            self.assertTrue(conflict["conflict"])
            self.assertEqual(conflict["reason"], "already_exists")
            self.assertTrue(conflict["requires_confirmation"])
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


class RequestSessionStaysCleanTest(ConvergedApiTestBase):
    def test_mode_switches_do_not_write_through_the_request_session(self) -> None:
        # Access mode is persisted by the checkpoint, on its own connection. A write through
        # the request session would become a row lock in the caller's open transaction, and
        # the checkpoint would wait on it while holding the workspace lock (see the
        # PostgreSQL integration test for the real thing).
        from iruka_vfs.dependency_resolution import resolve_vfs_repositories

        handle = self._handle(1301, {"/workspace/files/demo.txt": "one"})
        repository_type = type(resolve_vfs_repositories().workspace)
        original = repository_type.update_workspace_metadata
        sessions_used: list[object] = []

        def recording(repository, db, **kwargs):
            sessions_used.append(db)
            return original(repository, db, **kwargs)

        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)
            with patch.object(repository_type, "update_workspace_metadata", recording):
                handle.run(db, "cat /workspace/files/demo.txt")
                with handle.agent_session(db) as shell:
                    self.assertEqual(self._mode(db, handle), "agent")
                    shell.run("echo two > /workspace/files/demo.txt")
                self.assertTrue(handle.flush())
            self.assertTrue(sessions_used, "the checkpoint should have written the metadata")
            self.assertFalse([used for used in sessions_used if used is db])
            self.assertEqual(self._mode(db, handle), "host")
            self.assertEqual(handle.workspace.metadata_json["virtual_access_mode"], "host")


if __name__ == "__main__":
    unittest.main()
