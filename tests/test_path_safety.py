from __future__ import annotations

import unittest

from tests import test_ephemeral_redis_flow as _redis_harness
from tests.test_hardening import _handle
from tests.test_workspace_converged_api import ConvergedApiTestBase
from tests.support import without_background_checkpoints


class PathSafetyTest(ConvergedApiTestBase):
    def test_copy_into_directory_checks_the_final_name_before_reporting_success(self) -> None:
        files = {
            "/workspace/a.txt": "new",
            "/workspace/d/a.txt": "old",
            "/workspace/other/a.txt/child": "nested",
        }
        handle = self._handle(2801, files)
        with self.SessionLocal() as db:
            for target in ("d", "/workspace/d/", "other", "d/a.txt", "."):
                with self.subTest(target=target):
                    result = handle.run(db, f"cp a.txt {target} && rm a.txt")
                    self.assertNotEqual(result["exit_code"], 0)
                    self.assertIn("already exists", result["stderr"])
                    self.assertEqual(result["artifacts"]["written_paths"], [])
                    self.assertTrue(result["artifacts"]["conflict"])
                    self.assertEqual(handle.read_directory(db, "/workspace"), files)

    def test_copy_reports_only_completed_files_on_a_later_conflict(self) -> None:
        files = {"/workspace/a": "a", "/workspace/b": "b", "/workspace/d/b": "old"}
        handle = self._handle(2802, files)
        with self.SessionLocal() as db:
            result = handle.run(db, "cp a b d/")
            self.assertNotEqual(result["exit_code"], 0)
            self.assertEqual(result["artifacts"]["written_paths"], ["/workspace/d/a"])
            self.assertEqual(handle.read_directory(db, "/workspace"), {**files, "/workspace/d/a": "a"})

    def test_mkdir_checks_both_destination_and_intermediate_directories(self) -> None:
        handle = self._handle(2803, {})
        with self.SessionLocal() as db:
            for path in (
                "../extra/new",
                "/workspace/../extra",
                "new/../../extra",
                "../extra/../workspace/back",
                "new/../../other/../workspace/back",
            ):
                with self.subTest(path=path):
                    result = handle.run(db, f"mkdir -p {path}")
                    self.assertNotEqual(result["exit_code"], 0)
                    self.assertIn("outside workspace", result["stderr"])
                    self.assertEqual(handle.run(db, "ls /")["stdout"], "workspace/")
                    self.assertEqual(handle.file_tree(db)["children"], [])

    def test_removal_and_move_reject_dot_and_dotdot_before_resolving_them(self) -> None:
        handle = self._handle(2809, {"/workspace/x/sub/file": "keep"})
        with self.SessionLocal() as db:
            self.assertEqual(handle.run(db, "mkdir d")["exit_code"], 0)
            before = handle.file_tree(db)
            for command in (
                "rmdir d/.",
                "rmdir x/sub/../",
                "mv x/. z",
                "mv /workspace/x/sub/.. z",
                "mv x/sub/..// z",
                "rm -rf x/sub/..",
            ):
                with self.subTest(command=command):
                    result = handle.run(db, command)
                    self.assertNotEqual(result["exit_code"], 0)
                    self.assertIn("'.' or '..'", result["stderr"])
                    self.assertEqual(handle.file_tree(db), before)
            # A dot used as the destination still names the current directory.
            self.assertEqual(handle.run(db, "mv x/sub/file .")["exit_code"], 0)
            self.assertEqual(handle.read_file(db, "file"), "keep")

    def test_directory_parts_are_valid_when_they_refer_to_directories(self) -> None:
        handle = self._handle(2804, {"/workspace/a.txt": "content"})
        with self.SessionLocal() as db:
            result = handle.run(
                db,
                "mkdir d/ && cd d/ && mkdir -p ../other/deep/ && cp ../a.txt /workspace/other/deep/",
            )
            self.assertEqual(result["exit_code"], 0, result["stderr"])
            self.assertEqual(handle.read_file(db, "other/deep/a.txt"), "content")
            self.assertEqual(handle.run(db, "rm -r ../other/")["exit_code"], 0)
            self.assertEqual(handle.read_directory(db, "/workspace"), {"/workspace/a.txt": "content"})

    def test_file_cannot_be_a_directory_component_or_a_directory_target(self) -> None:
        files = {"/workspace/a.txt": "keep", "/workspace/d/b.txt": "other"}
        handle = self._handle(2805, files)
        with self.SessionLocal() as db:
            for command in (
                "rm a.txt/",
                "rm -f a.txt//",
                "rm a.txt/.",
                "rm a.txt/../d/b.txt",
                "rm -r d/.",
                "cat a.txt/.",
                "mkdir a.txt/",
                "cp a.txt d/b.txt/",
                "mv a.txt d/b.txt/",
                "mv -t d/b.txt a.txt",
                "cp -t missing a.txt",
                "echo new >| a.txt/",
                "echo new > a.txt/",
                "touch new/",
            ):
                with self.subTest(command=command):
                    result = handle.run(db, command)
                    self.assertNotEqual(result["exit_code"], 0)
                    self.assertEqual(handle.read_directory(db, "/workspace"), files)

    def test_glob_with_a_trailing_slash_selects_only_directories(self) -> None:
        handle = self._handle(2806, {"/workspace/keep": "file", "/workspace/d/child": "child"})
        with self.SessionLocal() as db:
            result = handle.run(db, "rm -r */")
            self.assertEqual(result["exit_code"], 0, result["stderr"])
            self.assertEqual(handle.read_directory(db, "/workspace"), {"/workspace/keep": "file"})

    def test_subshell_returns_home_if_it_removed_the_original_directory(self) -> None:
        handle = self._handle(2808, {"/workspace/d/child": "child"})
        with self.SessionLocal() as db:
            result = handle.run(db, "cd d && (cd .. && rm -r d) && pwd")
            self.assertEqual(result["exit_code"], 0, result["stderr"])
            self.assertEqual(result["cwd"], "/workspace")


class RedisDirectoryTest(unittest.TestCase):
    def setUp(self) -> None:
        _redis_harness.EphemeralRedisFlowTest.setUp(self)
        self.addCleanup(_redis_harness.EphemeralRedisFlowTest.tearDown, self)
        self.addCleanup(without_background_checkpoints(self.SessionLocal).close)

    def test_relative_paths_and_pwd_see_uncheckpointed_directories(self) -> None:
        handle = _handle(2807, {})
        with self.SessionLocal() as db:
            with handle.agent_session(db) as shell:
                self.assertEqual(shell.run("mkdir -p fresh/nested && cd fresh/nested")["exit_code"], 0)
                self.assertEqual(shell.run("pwd")["stdout"], "/workspace/fresh/nested")
                self.assertEqual(shell.run("mkdir -p ../sibling")["exit_code"], 0)
                self.assertEqual(shell.run("(cd ../sibling) && pwd")["stdout"], "/workspace/fresh/nested")
                self.assertEqual(shell.run("rm -r ../sibling")["exit_code"], 0)
                self.assertNotEqual(shell.run("rm -r /workspace/fresh")["exit_code"], 0)
            self.assertEqual(handle.run(db, "pwd")["stdout"], "/workspace/fresh/nested")
            handle.close(db)
