"""The two sides of the comparison: the virtual shell, and bash in a temporary directory."""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from benchmarks.agent_tasks.environment import TaskEnvironment

ROOT = "/workspace"


@dataclass(frozen=True)
class Outcome:
    exit_code: int
    stdout: str
    stderr: str = ""


class VirtualShell(TaskEnvironment):
    """The benchmark's in-memory workspace, addressed with paths relative to its root."""

    def __init__(self, files: dict[str, str], *, guidance: str = "full") -> None:
        super().__init__({f"{ROOT}/{path}": content for path, content in files.items()}, guidance=guidance)

    @property
    def workspace(self):
        return self._workspace

    @property
    def db(self):
        return self._db

    def new_session(self):
        """Another database session on the same engine: each thread needs its own."""
        return type(self._db)(bind=self._db.get_bind(), autoflush=False)

    def execute(self, command: str) -> Outcome:
        result = self.run(command)
        return Outcome(int(result["exit_code"]), str(result.get("stdout") or ""), str(result.get("stderr") or ""))

    def files(self) -> dict[str, str]:
        """Path -> content; a directory is a path that ends in a slash."""
        found = {path.removeprefix(f"{ROOT}/"): content for path, content in self.snapshot().items()}
        for path in self.execute(f"find {ROOT} -mindepth 1 -type d").stdout.splitlines():
            found[path.removeprefix(f"{ROOT}/") + "/"] = ""
        return found


class LocalShell:
    """bash on this computer. It only ever gets commands from ``cases.py``.

    ``execute`` starts a new bash per command, as the shell tool of a coding agent does.
    ``execute_in_session`` sends the command to one bash that stays open, which leaves out
    the start of the shell but not of the programs it calls.
    """

    _END = "__vfs_benchmark_end__"

    def __init__(self, files: dict[str, str]) -> None:
        bash = shutil.which("bash")
        if os.name != "posix" or bash is None:
            raise RuntimeError("the comparison needs bash on macOS or Linux")
        self._bash = bash
        # resolve(): on macOS the temporary directory is behind a symbolic link, and pwd shows the target.
        self._directory = Path(tempfile.mkdtemp(prefix="vfs-benchmark-")).resolve()
        self.root = self._directory / "workspace"
        # Byte order for sort and ls, as in the virtual shell; no start-up files.
        self._env = {"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C", "HOME": str(self._directory)}
        for path, content in files.items():
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content.encode("utf-8"))
        self._session: subprocess.Popen | None = None

    def execute(self, command: str) -> Outcome:
        done = subprocess.run(
            [self._bash, "-c", command],
            cwd=self.root, env=self._env, stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
        )
        return Outcome(done.returncode, self._text(done.stdout), self._text(done.stderr))

    def execute_in_session(self, command: str) -> Outcome:
        if self._session is None:
            self._session = subprocess.Popen(
                [self._bash], cwd=self.root, env=self._env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
        session = self._session
        session.stdin.write(f"{{ {command}\n}} </dev/null; printf '\\n{self._END}%d\\n' $?\n".encode())
        session.stdin.flush()
        output = bytearray()
        marker = f"\n{self._END}".encode()
        while True:
            line = session.stdout.readline()
            if not line:
                raise RuntimeError(f"bash ended during: {command}")
            output += line
            if line.startswith(marker[1:]):
                break
        text, _, code = bytes(output).rpartition(marker)
        return Outcome(int(code), self._text(text))

    def has_gnu_sed(self) -> bool:
        return self.execute("sed --version").exit_code == 0

    def files(self) -> dict[str, str]:
        """Path -> content; a directory is a path that ends in a slash."""
        found = {}
        for path in self.root.rglob("*"):
            name = str(path.relative_to(self.root))
            if path.is_dir():
                found[name + "/"] = ""
            else:
                found[name] = path.read_bytes().decode("utf-8", "replace")
        return found

    def close(self) -> None:
        if self._session is not None:
            self._session.stdin.close()
            self._session.wait(timeout=10)
            self._session.stdout.close()
        shutil.rmtree(self._directory, ignore_errors=True)

    def _text(self, data: bytes) -> str:
        return data.decode("utf-8", "replace").replace(str(self.root), ROOT)
