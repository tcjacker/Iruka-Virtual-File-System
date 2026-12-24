from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from benchmarks.agent_tasks import environment
from benchmarks.performance import __main__ as command_line
from benchmarks.performance import cases, measure
from benchmarks.performance.backends import LocalShell, Outcome, VirtualShell
from benchmarks.performance.report import MEANING, to_markdown

HAS_BASH = os.name == "posix" and shutil.which("bash") is not None


class _BenchmarkCase(unittest.TestCase):
    def setUp(self) -> None:
        # Other test classes configure the library for their own profile.
        environment.reset_configuration()
        self.addCleanup(environment.reset_configuration)


class VirtualSideTest(_BenchmarkCase):
    """No numbers are asserted: only that every measurement runs and reports."""

    def test_every_speed_case_succeeds(self) -> None:
        rows = measure.measure_commands(20, 1, local=False)
        self.assertEqual([row["id"] for row in rows], [case.id for case in cases.SPEED_CASES])
        self.assertTrue(all(row["vfs"]["median_ms"] > 0 for row in rows))

    def test_host_calls_and_threads(self) -> None:
        self.assertIn("flush_50_changes", measure.measure_host_api(60, 1))
        row = measure.measure_concurrency(20, 5, [1])[0]
        self.assertEqual((row["one_workspace_failed"], row["own_workspaces_failed"]), (0, 0))

    def test_the_report_without_a_local_side(self) -> None:
        with tempfile.TemporaryDirectory() as out, contextlib.redirect_stdout(io.StringIO()):
            code = command_line.main(
                ["--no-local", "--documents", "20", "--sizes", "20", "--threads", "1", "--repeats", "1", "--out", out]
            )
            self.assertEqual(code, 0)
            report = json.loads(next(Path(out).glob("*.json")).read_text(encoding="utf-8"))
            text = next(Path(out).glob("*.md")).read_text(encoding="utf-8")
        self.assertNotIn("parity", report)
        self.assertNotIn("bash", report["speed"][0])
        self.assertIn("## Larger workspaces", text)


class ClassifyTest(unittest.TestCase):
    def test_verdicts(self) -> None:
        table = [
            ("same", Outcome(0, "a\n"), Outcome(0, "a\n")),
            ("final_newline", Outcome(0, "a"), Outcome(0, "a\n")),
            ("spacing", Outcome(0, "5"), Outcome(0, "       5\n")),
            ("order", Outcome(0, "a\nb"), Outcome(0, "b\na\n")),
            ("paths", Outcome(0, "5 /workspace/a.md"), Outcome(0, "  5 a.md\n")),
            ("message", Outcome(0, "removed /workspace/a"), Outcome(0, "")),
            ("output", Outcome(0, "a"), Outcome(0, "a\nb\n")),
            ("exit_code", Outcome(1, ""), Outcome(2, "")),
            ("vfs_fails", Outcome(1, ""), Outcome(0, "")),
            ("local_fails", Outcome(0, ""), Outcome(1, "")),
        ]
        for verdict, ours, theirs in table:
            with self.subTest(verdict=verdict):
                self.assertEqual(measure.classify(ours, theirs, {}, {}), verdict)
                self.assertIn(verdict, MEANING)
        self.assertEqual(measure.classify(Outcome(0, ""), Outcome(0, ""), {"a": "1"}, {"a": "2"}), "files")


@unittest.skipUnless(HAS_BASH, "needs bash")
class LocalSideTest(_BenchmarkCase):
    def test_both_sides_start_from_the_same_files(self) -> None:
        virtual, computer = VirtualShell(cases.PARITY_FILES), LocalShell(cases.PARITY_FILES)
        self.addCleanup(virtual.close)
        self.addCleanup(computer.close)
        self.assertEqual(virtual.files(), computer.files())
        self.assertIn("docs/deep/", computer.files())
        self.assertEqual(computer.execute("pwd").stdout, "/workspace\n")

    def test_an_open_bash_gives_what_a_new_one_gives(self) -> None:
        computer = LocalShell(cases.PARITY_FILES)
        self.addCleanup(computer.close)
        for command in ("true", "cat docs/guide.md", "cat data/no_newline.txt", "false", "cat <<'EOF'\nx\nEOF"):
            with self.subTest(command=command):
                new, session = computer.execute(command), computer.execute_in_session(command)
                self.assertEqual((session.exit_code, session.stdout), (new.exit_code, new.stdout))

    def test_the_directory_is_removed(self) -> None:
        computer = LocalShell(cases.PARITY_FILES)
        self.assertTrue(computer.root.is_dir())
        computer.close()
        self.assertFalse(computer.root.parent.exists())

    def test_every_speed_case_succeeds_on_both_sides(self) -> None:
        rows = measure.measure_commands(20, 1)
        self.assertTrue(all({"vfs", "bash", "session"} <= set(row) for row in rows))

    def test_changes_to_files_match(self) -> None:
        # The text of an answer may differ between platforms; what a command does to files may not.
        rows = measure.compare_behaviour()
        self.assertEqual([row["id"] for row in rows if row["verdict"] == "files"], [])
        text = to_markdown(
            {"computer": "c", "commit": "", "settings": {"documents": 20, "repeats": 1, "guidance": "full"}, "parity": rows}
        )
        self.assertIn("### Different by design", text)


if __name__ == "__main__":
    unittest.main()
