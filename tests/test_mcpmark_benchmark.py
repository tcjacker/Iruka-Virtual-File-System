from __future__ import annotations

import contextlib
import hashlib
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from benchmarks.agent_tasks import environment, mcpmark, providers
from benchmarks.agent_tasks.runner import run_task

_NAME = "easy/shelf/tidy"
_VERIFY = """
import os, sys
from pathlib import Path
root = Path(os.environ["FILESYSTEM_TEST_DIR"])
if not (root / "done").is_dir() or not (root / "empty").is_dir():
    print("❌ a directory is missing")
    sys.exit(1)
if (root / "photo.jpg").stat().st_size != 400 or (root / "note.txt").read_bytes() != b"one\\r\\ntwo":
    print("❌ a file changed on the way")
    sys.exit(1)
"""


class _BenchmarkCase(unittest.TestCase):
    def setUp(self) -> None:
        environment.reset_configuration()
        self.addCleanup(environment.reset_configuration)


class MadeUpDataTest(_BenchmarkCase):
    """The loader and the check, on a small stand-in for the download."""

    def setUp(self) -> None:
        super().setUp()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name)
        folder = self.data / "tasks" / _NAME
        folder.mkdir(parents=True)
        (folder / "description.md").write_text("Make a directory `done`.\n", encoding="utf-8")
        (folder / "verify.py").write_text(_VERIFY, encoding="utf-8")
        self._archive({"shelf/note.txt": b"one\r\ntwo", "shelf/photo.jpg": b"\xff\xd8\0" + b"x" * 397,
                       "shelf/empty/": b"", "__MACOSX/shelf/._note.txt": b"\0"})
        self._patch(REFERENCES={_NAME: ("mkdir ROOT/done",)})

    def _patch(self, **values) -> None:
        for name, value in values.items():
            patcher = patch.object(mcpmark, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _archive(self, entries: dict[str, bytes]) -> None:
        archive = self.data / "zips" / "shelf.zip"
        archive.parent.mkdir(exist_ok=True)
        with zipfile.ZipFile(archive, "w") as opened:
            for name, content in entries.items():
                opened.writestr(zipfile.ZipInfo(name, (2025, 7, 9, 23, 40, 2)), content)
        digests = {
            str(path.relative_to(self.data)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in self.data.rglob("*") if path.is_file()
        }
        self._patch(_manifest=lambda: {"sha256": digests})

    def test_the_starting_state_reaches_the_workspace(self) -> None:
        (task,) = mcpmark.load_tasks(self.data)
        self.assertEqual((task.id, task.category), ("mcpmark/easy/shelf/tidy", "mcpmark easy"))
        self.assertIn("/workspace/shelf", task.prompt)
        workspace = environment.TaskEnvironment(task.files, directories=task.directories, modified=task.modified)
        self.addCleanup(workspace.close)
        listing = workspace.run("ls -l /workspace/shelf")["stdout"]
        self.assertIn("size=400 version=1 mtime=2025-07-09T15:40:02 photo.jpg", listing)
        self.assertIn("empty/", listing)
        self.assertNotIn("/workspace/__MACOSX", workspace.snapshot().directories)

    def test_the_check_runs_the_verification_script_on_the_result(self) -> None:
        (task,) = mcpmark.load_tasks(self.data)
        result = run_task(task, providers.ScriptedProvider(task.reference))
        self.assertTrue(result.clean, result.failures or result.error)
        result = run_task(task, providers.ScriptedProvider(("pwd",)))
        self.assertEqual(result.failures, ["a directory is missing"])

    def test_a_changed_file_is_refused(self) -> None:
        (self.data / "tasks" / _NAME / "verify.py").write_text("raise SystemExit(0)", encoding="utf-8")
        with self.assertRaisesRegex(mcpmark.McpMarkDataError, "1 MCPMark files are missing or changed"):
            mcpmark.load_tasks(self.data)

    def test_a_path_out_of_the_archive_is_refused(self) -> None:
        self._archive({"shelf/../../note.txt": b"x"})
        with self.assertRaisesRegex(mcpmark.McpMarkDataError, "unsafe path"):
            mcpmark.load_tasks(self.data)

    def test_the_result_stays_inside_the_target_directory(self) -> None:
        with self.assertRaisesRegex(ValueError, "leaves the test directory"):
            mcpmark.write_state({"/workspace/shelf/../../x": "x"}, "/workspace/shelf", self.data / "out")
        self.assertFalse((self.data / "x").exists())


class DownloadTest(_BenchmarkCase):
    def test_a_download_that_does_not_match_is_not_saved(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(mcpmark.urllib.request, "urlopen", side_effect=lambda *_, **__: io.BytesIO(b"other")):
                with self.assertRaisesRegex(mcpmark.McpMarkDataError, "nothing was saved"):
                    mcpmark.fetch(Path(directory))
            self.assertEqual([path for path in Path(directory).rglob("*") if path.is_file()], [])

    def test_the_manifest_and_the_references_name_the_same_40_tasks(self) -> None:
        names = json.loads(mcpmark.MANIFEST.read_text(encoding="utf-8"))["sha256"]
        tasks = {name.removeprefix("tasks/").removesuffix("/verify.py") for name in names if name.endswith("verify.py")}
        self.assertEqual(len(tasks), 40)
        self.assertEqual(tasks, set(mcpmark.REFERENCES))

    def test_the_command_line_says_how_to_get_the_data(self) -> None:
        from benchmarks.agent_tasks.__main__ import main

        with tempfile.TemporaryDirectory() as directory:
            error = mcpmark.McpMarkDataError(f"download them with: {mcpmark.FETCH_COMMAND}")
            with patch.object(mcpmark, "load_tasks", side_effect=error):
                with contextlib.redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(main(["--suite", "mcpmark", "--out", directory]), 2)
        self.assertIn(mcpmark.FETCH_COMMAND, err.getvalue())


@unittest.skipIf(mcpmark.missing_files(), f"MCPMark data not downloaded: {mcpmark.FETCH_COMMAND}")
class ReferenceSolutionTest(_BenchmarkCase):
    def test_every_task_is_solvable_and_its_check_tells_done_from_not_done(self) -> None:
        for task in mcpmark.load_tasks():
            with self.subTest(task=task.id):
                self.assertTrue(task.check(dict(task.files), "", task.files))
                result = run_task(task, providers.ScriptedProvider(task.reference))
                self.assertTrue(result.clean, result.failures or result.error or result.commands)


if __name__ == "__main__":
    unittest.main()
