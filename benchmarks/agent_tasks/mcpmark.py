"""The 40 filesystem tasks of MCPMark, run in the virtual shell.

MCPMark (https://github.com/eval-sys/mcpmark, Apache-2.0) is not part of this repository.
``python -m benchmarks.agent_tasks.mcpmark`` downloads the task texts, their verification
scripts and the starting files (about 53 MB) into ``benchmark_data/mcpmark``, which is
git-ignored. ``mcpmark_manifest.json`` pins the commit and the SHA-256 of every file; a file
that does not match is refused, because the verification scripts are run on this computer.

Scoring is MCPMark's own: the final workspace is written to a temporary directory and the
task's unchanged ``verify.py`` runs on it.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from functools import lru_cache, partial
from pathlib import Path, PurePosixPath

from benchmarks.agent_tasks.mcpmark_reference import REFERENCES
from benchmarks.agent_tasks.tasks import Files, Task

DATA_DIR = Path(__file__).resolve().parents[2] / "benchmark_data" / "mcpmark"
MANIFEST = Path(__file__).with_name("mcpmark_manifest.json")
FETCH_COMMAND = "python -m benchmarks.agent_tasks.mcpmark"
# A workspace holds text. A binary file becomes a text of the same size, up to this many bytes:
# no task looks at larger sizes other than to compare them with much smaller ones.
MAX_PLACEHOLDER_BYTES = 1024 * 1024
VERIFY_TIMEOUT_SECONDS = 60
# The archives were made in China; zip timestamps carry the local time.
_ARCHIVE_UTC_OFFSET = timedelta(hours=8)

_INTRO = """The test directory of this task is {root}. It is also what the task calls the main directory, \
the current directory, the test environment root or the given directory. Work only inside it.

"""


class McpMarkDataError(RuntimeError):
    """The downloaded data is missing or is not what the manifest says."""


@lru_cache(maxsize=1)
def _manifest() -> dict:
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


def _url(name: str) -> str:
    source = _manifest()
    if name.startswith("zips/"):
        return f"{source['archives']}/{name.removeprefix('zips/')}"
    return f"{source['repository_raw']}/{source['commit']}/tasks/filesystem/{name.removeprefix('tasks/')}"


def _is_current(path: Path, digest: str) -> bool:
    return path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == digest


def missing_files(data_dir: Path = DATA_DIR) -> list[str]:
    return [name for name, digest in _manifest()["sha256"].items() if not _is_current(data_dir / name, digest)]


def fetch(data_dir: Path = DATA_DIR) -> int:
    """Download what is missing or different; return how many files that were."""

    def download(name: str) -> None:
        with urllib.request.urlopen(_url(name), timeout=120) as response:
            content = response.read()
        if hashlib.sha256(content).hexdigest() != _manifest()["sha256"][name]:
            raise McpMarkDataError(f"{_url(name)} is not the file the manifest pins; nothing was saved")
        target = data_dir / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    names = missing_files(data_dir)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(download, names))
    return len(names)


def _as_text(content: bytes) -> str:
    try:
        text = content.decode("utf-8")
        if "\0" not in text:
            return text
    except UnicodeDecodeError:
        pass
    size = min(len(content), MAX_PLACEHOLDER_BYTES)
    return "[binary file]"[:size].ljust(size)


@lru_cache(maxsize=None)
def _starting_state(archive: Path) -> tuple[Files, tuple[str, ...], dict[str, datetime]]:
    """Files, directories and modification times (naive UTC) under /workspace."""
    files: Files = {}
    directories: list[str] = []
    modified: dict[str, datetime] = {}
    with zipfile.ZipFile(archive) as opened:
        for entry in opened.infolist():
            path = PurePosixPath(entry.filename)
            if path.parts[0] == "__MACOSX":
                continue
            if path.is_absolute() or ".." in path.parts:
                raise McpMarkDataError(f"{archive.name}: unsafe path {entry.filename}")
            target = f"/workspace/{path}"
            if entry.is_dir():
                directories.append(target)
                continue
            files[target] = _as_text(opened.read(entry))
            modified[target] = datetime(*entry.date_time) - _ARCHIVE_UTC_OFFSET
    return files, tuple(directories), modified


def write_state(files: Files, root: str, target: Path) -> None:
    """Write the part of a workspace under ``root`` to the real directory ``target``."""
    base = target.resolve()

    def real(path: str) -> Path:
        found = (base / PurePosixPath(path).relative_to(root)).resolve()
        if not found.is_relative_to(base):
            raise ValueError(f"path leaves the test directory: {path}")
        return found

    for path in getattr(files, "directories", ()):
        if path == root or path.startswith(f"{root}/"):
            real(path).mkdir(parents=True, exist_ok=True)
    for path, content in files.items():
        if path.startswith(f"{root}/"):
            file = real(path)
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(content.encode("utf-8"))


def _verify(script: Path, root: str, files: Files, answer: str, initial: Files) -> list[str]:
    """MCPMark's own check. It looks at the files only, never at the final message."""
    with tempfile.TemporaryDirectory(prefix="mcpmark-") as directory:
        try:
            write_state(files, root, Path(directory))
            done = subprocess.run(
                [sys.executable, "-I", "-X", "utf8", str(script)],
                env={"PATH": os.environ.get("PATH", ""), "FILESYSTEM_TEST_DIR": directory},
                cwd=directory, capture_output=True, text=True, encoding="utf-8", timeout=VERIFY_TIMEOUT_SECONDS,
            )
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            return [f"could not be verified: {exc}"]
    if done.returncode == 0:
        return []
    problems = [line.strip(" ❌") for line in done.stdout.splitlines() if "❌" in line]
    return problems or [(done.stderr or done.stdout).strip()[-300:] or f"verify.py exited {done.returncode}"]


def load_tasks(data_dir: Path = DATA_DIR) -> list[Task]:
    """All tasks, easy ones first. Raises McpMarkDataError when the data was not downloaded."""
    missing = missing_files(data_dir)
    if missing:
        raise McpMarkDataError(
            f"{len(missing)} MCPMark files are missing or changed in {data_dir}; download them with: {FETCH_COMMAND}"
        )
    tasks = []
    for level in ("easy", "standard"):
        for description in sorted((data_dir / "tasks" / level).glob("*/*/description.md")):
            folder = description.parent
            category, name = folder.parent.name, folder.name
            task_id = f"mcpmark/{level}/{category}/{name}"
            root = f"/workspace/{category}"
            files, directories, modified = _starting_state(data_dir / "zips" / f"{category}.zip")
            reference = REFERENCES[f"{level}/{category}/{name}"]
            tasks.append(
                Task(
                    id=task_id,
                    category=f"mcpmark {level}",
                    prompt=_INTRO.format(root=root) + description.read_text(encoding="utf-8").strip(),
                    files=files,
                    check=partial(_verify, folder / "verify.py", root),
                    reference=tuple(re.sub(r"\bROOT\b", root, command) for command in reference),
                    directories=directories,
                    modified=modified,
                )
            )
    return tasks


def main() -> int:
    try:
        count = fetch()
    except (OSError, McpMarkDataError) as exc:
        print(f"download failed: {exc}", file=sys.stderr)
        return 1
    print(f"{count} files downloaded, the rest was there; data in {DATA_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
