"""find expressions must select the same paths for reads, -exec and -delete."""
from __future__ import annotations

from tests.test_shell_commands import ShellCommandsTestBase


FILES = {
    "/workspace/x/a.txt": "alpha",
    "/workspace/x/b.md": "markdown",
    "/workspace/x/b.txt": "beta",
    "/workspace/x/sub/A.TXT": "upper",
    "/workspace/x/sub/empty": "",
}


class FindExpressionTest(ShellCommandsTestBase):
    def test_print0_preserves_embedded_newlines_through_xargs(self) -> None:
        files = {"/workspace/x/first\nsecond": "one", "/workspace/x/two words": "two"}
        commands = ["find x -type f -print0", "find x -type f -print0 | xargs -0 cat"]
        (listed, piped), _ = self._run_all(commands, files)
        self.assertEqual(listed["stdout"], "x/first\nsecond\0x/two words\0")
        self.assertEqual(piped["exit_code"], 0, piped["stderr"])
        self.assertEqual(piped["stdout"], "onetwo")

    def test_and_precedes_or_and_options_limit_the_whole_search(self) -> None:
        cases = {
            "find x -name 'b*' -name '*.txt'": "x/b.txt",
            "find x -type f -a -name 'b*' -and -name '*.txt'": "x/b.txt",
            "find x -type d -o -name 'b*' -name '*.txt'": "x\nx/b.txt\nx/sub",
            r"find x \( -type d -o -name 'b*' \) -name '*.txt'": "x/b.txt",
            r"find x -mindepth 1 -maxdepth 1 -not \( -name 'b*' -or -type d \)": "x/a.txt",
            "find x -type f ! ! -iname a.txt": "x/a.txt\nx/sub/A.TXT",
            r"find x ! \( -type f -a ! -empty \)": "x\nx/sub\nx/sub/empty",
            "find x -name a.txt -o -name b.txt -print": "x/b.txt",
            "find x -type l -o -path 'x/sub/*' -printf '%P\\n'": "sub/A.TXT\nsub/empty",
        }
        results, tree = self._run_all(list(cases), FILES)
        for (command, expected), result in zip(cases.items(), results, strict=True):
            with self.subTest(command=command):
                self.assertEqual((result["exit_code"], result["stderr"], result["stdout"]), (0, "", expected))
        self.assertEqual(tree, FILES)

    def test_negating_type_never_deletes_the_excluded_files(self) -> None:
        with self.assertLogs("iruka_vfs", level="ERROR"):
            results, tree = self._run_all(["mkdir x/unused", "find x ! -type f -delete"], FILES)
        result = results[1]
        self.assertEqual(result["exit_code"], 1)
        self.assertIn("directory not empty", result["stderr"])
        self.assertEqual(result["artifacts"]["removed_paths"], ["/workspace/x/unused"])
        self.assertEqual(tree, FILES)

    def test_delete_only_reaches_the_matching_branch(self) -> None:
        for expression, deleted in (
            ("-name 'b*' -name '*.txt'", ["b.txt"]),
            ("-name a.txt -o -name b.txt", ["b.txt"]),
            (r"\( -name a.txt -o -name b.txt \)", ["a.txt", "b.txt"]),
            (r"-type f ! \( -name 'b*' -o -path '*/sub/*' \)", ["a.txt"]),
        ):
            with self.subTest(expression=expression):
                (result,), tree = self._run_all([f"find x {expression} -delete"], FILES)
                expected = [f"/workspace/x/{name}" for name in deleted]
                self.assertEqual(result["exit_code"], 0, result["stderr"])
                self.assertEqual(result["artifacts"]["removed_paths"], expected)
                self.assertEqual(tree, {path: content for path, content in FILES.items() if path not in expected})

    def test_delete_checks_empty_directories_after_their_children(self) -> None:
        (result,), tree = self._run_all(
            ["find x -mindepth 1 -empty -delete"], {"/workspace/x/sub/empty": ""}
        )
        self.assertEqual(result["exit_code"], 0, result["stderr"])
        self.assertEqual(result["artifacts"]["removed_paths"], ["/workspace/x/sub", "/workspace/x/sub/empty"])
        self.assertEqual(tree, {})

    def test_delete_does_not_leave_a_dangling_working_directory(self) -> None:
        with self.assertLogs("iruka_vfs", level="ERROR"):
            results, tree = self._run_all(["cd x", "find . -delete", "pwd", "touch ok"], FILES)
        self.assertIn("current directory", results[1]["stderr"])
        self.assertEqual(results[2]["stdout"], "/workspace/x")
        self.assertEqual(tree, {"/workspace/x/ok": ""})

    def test_exec_uses_the_same_short_circuit_rules_as_delete(self) -> None:
        (result,), tree = self._run_all([r"find x -name a.txt -o -name b.txt -exec rm {} \;"], FILES)
        self.assertEqual(result["exit_code"], 0, result["stderr"])
        self.assertEqual(tree, {path: content for path, content in FILES.items() if path != "/workspace/x/b.txt"})

    def test_exec_visits_every_selected_file_even_when_output_is_empty_or_repeated(self) -> None:
        files = {"/workspace/x/a": "", "/workspace/x/b": "line\n", "/workspace/x/c": "line\n"}
        results, _ = self._run_all(
            [r"find x -type f -exec cat {} \;", r"find x -type f -exec grep -c missing {} \;"], files
        )
        self.assertEqual([result["stdout"] for result in results], ["line\nline", "0\n0\n0"])

    def test_batch_exec_validates_the_placeholder_before_running_the_command(self) -> None:
        files = {**FILES, "/workspace/keep": "outside x"}
        commands = [
            "find x -type f -exec rm {} keep +",
            "find x -type f -exec rm {} {} +",
            "find x -type f -exec rm {}.bak {} +",
            "find x -type f -exec rm {}.bak +",
            "find x -type f -exec {} +",
        ]
        with self.assertLogs("iruka_vfs", level="ERROR"):
            results, tree = self._run_all(commands, files)
        for command, result in zip(commands, results, strict=True):
            with self.subTest(command=command):
                self.assertEqual(result["exit_code"], 1, result)
                self.assertIn("immediately before +", result["stderr"])
        self.assertEqual(tree, files)
        (valid,), tree = self._run_all(["find x -type f -exec rm {} +"], files)
        self.assertEqual(valid["exit_code"], 0, valid["stderr"])
        self.assertEqual(tree, {"/workspace/keep": "outside x"})

    def test_negated_globs_preserve_literal_wildcards_and_digit_names(self) -> None:
        files = {f"/workspace/x/{name}": name for name in ["1", "2.txt", "a*b", "a?b", "axb"]}
        for expression, kept in (
            ("-name '[[:digit:]]*'", ["1", "2.txt"]),
            ("-iname '[[:digit:]]*.TXT'", ["2.txt"]),
            (r"-name 'a\*b'", ["a*b"]),
            (r"-path 'x/a\?b'", ["a?b"]),
        ):
            with self.subTest(expression=expression):
                (result,), tree = self._run_all([f"find x -type f ! {expression} -delete"], files)
                self.assertEqual(result["exit_code"], 0, result["stderr"])
                self.assertEqual(tree, {f"/workspace/x/{name}": name for name in kept})

    def test_unsupported_globs_cannot_invert_to_a_match_for_every_file(self) -> None:
        commands = [
            "find x -type f ! -name '[[:unknown:]]*' -delete",
            "find x -type f ! -iname '[[:upper:]]*' -delete",
            "find x -type f ! -path '*[[:space:]]*' -exec rm {} +",
            "find x -type f ! -wholename 'x/[^a]*' -delete",
            r"find x -type f ! -name '[a\*]*' -delete",
        ]
        with self.assertLogs("iruka_vfs", level="ERROR"):
            results, tree = self._run_all(commands, FILES)
        for command, result in zip(commands, results, strict=True):
            with self.subTest(command=command):
                self.assertEqual(result["exit_code"], 1, result)
                self.assertIn("find:", result["stderr"])
        self.assertEqual(tree, FILES)

    def test_malformed_or_unsupported_expressions_cannot_run_actions(self) -> None:
        commands = [
            r"find x \( -name '*.txt' -delete",
            r"find x -type f -delete \)",
            r"find x \( \) -delete",
            "find x -o -delete",
            "find x -name '*.txt' -a -o -delete",
            "find x -delete -name a.txt",
            "find x ! -delete",
            r"find x ! \( -type f -delete \)",
            "find x -type f -print -delete",
            "find x -type f -unsupported -delete",
            r"find x -exec rm {} \; -o -type f",
            r"find x -exec rm {} \; -delete",
            "find x -type f -o",
            "find x -not",
        ]
        with self.assertLogs("iruka_vfs", level="ERROR"):
            results, tree = self._run_all(commands, FILES)
        for command, result in zip(commands, results, strict=True):
            with self.subTest(command=command):
                self.assertEqual(result["exit_code"], 1, result)
                self.assertIn("find:", result["stderr"])
                self.assertFalse(result["artifacts"].get("removed_paths"))
        self.assertEqual(tree, FILES)
