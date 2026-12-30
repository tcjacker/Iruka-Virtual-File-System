"""The command prefix selects ls and grep without the agent convenience defaults."""
from __future__ import annotations

from unittest.mock import patch

from iruka_vfs import constants
from tests.test_shell_commands import ShellCommandsTestBase


FILES = {
    "/workspace/docs/a": "start\nneedle\n",
    "/workspace/docs/z/b": "second needle\n",
    "/workspace/docs/.draft": "private\n",
    "/workspace/docs/.cache/c": "cache\n",
    "/workspace/-r": "option\n",
}


class CommandParityTest(ShellCommandsTestBase):
    def test_listing_presets_are_local_to_each_command(self) -> None:
        commands = {
            "ls docs": ".cache/\nz/\n.draft\na",
            "command ls docs": "a\nz\n",
            "command ls -A docs": ".cache\n.draft\na\nz\n",
            "command ls -a docs": ".\n..\n.cache\n.draft\na\nz\n",
            "command ls -pr docs": "z/\na\n",
            "command ls -d docs/a docs/ docs/z": "docs/\ndocs/a\ndocs/z\n",
            "command ls -Fd docs": "docs/\n",
            "command ls docs/a": "docs/a\n",
            "command -- ls -- -r": "-r\n",
            "command ls -R docs": "docs:\na\nz\n\ndocs/z:\nb\n",
            "command ls -aR docs/.cache": "docs/.cache:\n.\n..\nc\n",
            "command ls docs | wc -l": "2",
            "ls -1a docs": ".cache/\nz/\n.draft\na",
        }
        self._expect_stdout(commands)

    def test_directory_search_and_printed_paths(self) -> None:
        commands = {
            "grep needle docs": "/workspace/docs/a:2:needle\n/workspace/docs/z/b:1:second needle",
            "command grep -r needle docs": "docs/a:needle\ndocs/z/b:second needle\n",
            "command grep -rn needle ./docs": "./docs/a:2:needle\n./docs/z/b:1:second needle\n",
            "command grep --directories=recurse -l needle docs/": "docs/a\ndocs/z/b\n",
            "command grep -d skip -r -h needle docs": "needle\nsecond needle\n",
            "command grep -H needle docs/a": "docs/a:needle\n",
            "command grep -rdskip needle docs docs/a": "docs/a:needle\n",
            "command grep -nc needle docs/a docs/a": "docs/a:1\ndocs/a:1\n",
            "command grep -n needle < docs/a": "2:needle\n",
            "printf 'a\\n\\nb\\n' | command grep '^$' | wc -l": "1",
            "cat docs/a | command grep -q needle": "",
            "command grep -c needle docs/a > count && cat count": "1\n",
            "grep -d recurse needle docs": "/workspace/docs/a:2:needle\n/workspace/docs/z/b:1:second needle",
        }
        self._expect_stdout(commands)

    def _expect_stdout(self, commands: dict[str, str]) -> None:
        results, _ = self._run_all(list(commands), FILES)
        for (command, expected), result in zip(commands.items(), results, strict=True):
            with self.subTest(command=command):
                self.assertEqual((result["exit_code"], result["stderr"], result["stdout"]), (0, "", expected))

    def test_grep_directory_skip_read_and_error_status_are_distinct(self) -> None:
        directory = "grep: docs: Is a directory"
        cases = {
            "command grep needle docs": (2, "", directory),
            "grep -d read needle docs": (2, "", directory),
            "command grep -s needle docs": (2, "", ""),
            "command grep --directories=skip needle docs": (1, "", ""),
            "command grep needle docs docs/a": (2, "docs/a:needle\n", directory),
            "command grep missing docs/a": (1, "", ""),
            "command grep needle missing": (2, "", "grep: missing: No such file or directory"),
        }
        with self.assertLogs("iruka_vfs", level="ERROR"):
            results, _ = self._run_all(list(cases), FILES)
        for (command, expected), result in zip(cases.items(), results, strict=True):
            with self.subTest(command=command):
                self.assertEqual((result["exit_code"], result["stdout"], result["stderr"]), expected)

    def test_wrong_options_are_not_interpreted_as_recursion(self) -> None:
        commands = [
            "command grep --directories= needle docs",
            "command grep -d unknown -r needle docs",
            "command grep --directories",
            "command grep -E '[' docs/a",
            "rg -d recurse needle docs",
        ]
        with self.assertLogs("iruka_vfs", level="ERROR"):
            results, _ = self._run_all(commands, FILES)
        for command, result in zip(commands, results, strict=True):
            with self.subTest(command=command):
                self.assertNotEqual(result["exit_code"], 0)
                self.assertTrue(result["stderr"])
                self.assertFalse(result["stdout"])

    def test_basic_regex_conversion_preserves_the_repeat_limit(self) -> None:
        commands = [r"grep '\(a\+\)\+' docs/a", r"command grep '\(a\+\)\+' docs/a"]
        with patch.object(constants, "VFS_REGEX_REJECT_NESTED_REPEAT", True), self.assertLogs("iruka_vfs", level="ERROR"):
            results, _ = self._run_all(commands, FILES)
        for command, result in zip(commands, results, strict=True):
            with self.subTest(command=command):
                self.assertEqual(result["exit_code"], 1)
                self.assertIn("repetition nested", result["stderr"])

    def test_prefix_never_executes_another_program_or_bypasses_write_rules(self) -> None:
        commands = [
            "command sh",
            "command /bin/ls",
            "command -- rm docs/a",
            "command " * 1100 + "ls docs",
            "command ls docs > docs/a",
            "command grep needle docs/a > /outside",
            "command grep needle docs && rm docs/a",
        ]
        with self.assertLogs("iruka_vfs", level="ERROR"):
            results, files = self._run_all(commands, FILES)
        for command, result in zip(commands, results, strict=True):
            with self.subTest(command=command[:60]):
                self.assertNotEqual(result["exit_code"], 0)
        self.assertEqual(files, FILES)
