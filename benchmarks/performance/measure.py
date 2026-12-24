"""The measurements. Each function returns plain dicts, ready for JSON."""
from __future__ import annotations

import logging
import statistics
import threading
import time
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import asdict
from typing import Any

from benchmarks.performance.backends import LocalShell, Outcome, VirtualShell
from benchmarks.performance.cases import (
    PARITY_CASES,
    PARITY_FILES,
    SPEED_CASES,
    ParityCase,
    SpeedCase,
    doc_path,
    fill,
    speed_files,
)

WARM_UP = 2


def percentiles(samples: Iterable[float]) -> dict[str, float]:
    """Median and p95 in milliseconds, from seconds."""
    ordered = sorted(sample * 1000 for sample in samples)
    return {
        "median_ms": round(statistics.median(ordered), 3),
        "p95_ms": round(ordered[max(-(-len(ordered) * 95 // 100) - 1, 0)], 3),
    }


def timed(action: Callable[[int], Any], repeats: int, prepare: Callable[[int], Any] | None = None) -> dict[str, float]:
    samples = []
    for repetition in range(repeats + WARM_UP):
        if prepare is not None:
            prepare(repetition)
        started = time.perf_counter()
        action(repetition)
        elapsed = time.perf_counter() - started
        if repetition >= WARM_UP:
            samples.append(elapsed)
    return percentiles(samples)


def _checked(execute: Callable[[str], Outcome], command: str) -> Outcome:
    outcome = execute(command)
    if outcome.exit_code != 0:
        raise RuntimeError(f"exit {outcome.exit_code} from {command!r}: {outcome.stderr[:300]}")
    return outcome


def _time_case(case: SpeedCase, command: str, execute, prepare_with, documents: int, repeats: int, offset: int = 0):
    """``offset`` keeps the file names of two measurements on one directory apart."""
    prepare = None
    if case.prepare:
        def prepare(repetition: int) -> None:
            _checked(prepare_with, fill(case.prepare, repetition + offset, documents))
    return timed(
        lambda repetition: _checked(execute, fill(command, repetition + offset, documents)), repeats, prepare
    )


def measure_commands(
    documents: int, repeats: int, *, guidance: str = "full", local: bool = True, only_scaling: bool = False
) -> list[dict[str, Any]]:
    """Time every speed case in the virtual shell and, with ``local``, in bash."""
    files = speed_files(documents)
    virtual = VirtualShell(files, guidance=guidance)
    computer = None
    try:
        computer = LocalShell(files) if local else None
        gnu_sed = computer.has_gnu_sed() if computer else True
        rows = []
        for case in SPEED_CASES:
            if only_scaling and not case.scales:
                continue
            row: dict[str, Any] = {
                "id": case.id,
                "command": case.command,
                "vfs": _time_case(case, case.command, virtual.execute, virtual.execute, documents, repeats),
            }
            if computer:
                command = case.command if gnu_sed else case.bsd_command or case.command
                row["bash"] = _time_case(case, command, computer.execute, computer.execute, documents, repeats)
                row["session"] = _time_case(
                    case, command, computer.execute_in_session, computer.execute, documents, repeats,
                    offset=repeats + WARM_UP,
                )
            rows.append(row)
        return rows
    finally:
        virtual.close()
        if computer:
            computer.close()


def measure_host_api(documents: int, repeats: int, *, guidance: str = "full") -> dict[str, dict[str, float]]:
    """What the host pays outside the shell: setup, file calls, saving."""
    files = speed_files(documents)
    started = time.perf_counter()
    shell = VirtualShell(files, guidance=guidance)
    results: dict[str, dict[str, float]] = {"create_workspace": {"median_ms": round((time.perf_counter() - started) * 1000, 1)}}
    workspace, db = shell.workspace, shell.db

    def change(count: int) -> Callable[[int], None]:
        def apply(repetition: int) -> None:
            for index in range(count):
                workspace.append(db, f"/workspace/{doc_path(index % documents)}", f"{repetition}\n")
        return apply

    def flush(_: int) -> None:
        if not workspace.flush(db):
            raise RuntimeError("flush did not save")

    try:
        results["read_file"] = timed(lambda i: workspace.read_file(db, f"/workspace/{doc_path(i % documents)}"), repeats)
        results["write_new_file"] = timed(lambda i: workspace.write(db, f"/workspace/tmp/host{i}.md", "x" * 2000), repeats)
        results["append"] = timed(lambda i: workspace.append(db, "/workspace/tmp/keep.txt", "line\n"), repeats)
        flush(0)
        results["flush_1_change"] = timed(flush, repeats, change(1))
        results["flush_50_changes"] = timed(flush, max(repeats // 4, 3), change(50))
        results["run_and_save"] = timed(
            lambda i: workspace.run(db, f"echo {i} >> tmp/keep.txt", guidance=guidance), repeats
        )
        return results
    finally:
        shell.close()


def measure_concurrency(documents: int, commands: int, threads: Iterable[int]) -> list[dict[str, Any]]:
    """Commands per second with several threads: all on one workspace, and one workspace each."""
    files = speed_files(documents)
    rows = []
    for count in threads:
        row: dict[str, Any] = {"threads": count}
        for layout in ("one_workspace", "own_workspaces"):
            shells = [VirtualShell(files) for _ in range(1 if layout == "one_workspace" else count)]
            errors: list[str] = []
            barrier = threading.Barrier(count + 1)

            def work(number: int) -> None:
                shell = shells[number % len(shells)]
                db = shell.new_session()
                try:
                    barrier.wait()
                    for index in range(commands):
                        # One write in five commands.
                        command = f"echo {index} >> tmp/log{number}.txt" if index % 5 == 0 else f"cat {doc_path(index % documents)}"
                        try:
                            result = shell.workspace.bash(db, command, agent=f"agent{number}")
                        except Exception as exc:  # noqa: BLE001 - a failure is a result here
                            errors.append(f"{type(exc).__name__}: {exc}")
                            continue
                        if result["exit_code"] != 0:
                            errors.append(result["stderr"])
                finally:
                    db.close()

            workers = [threading.Thread(target=work, args=(number,)) for number in range(count)]
            try:
                for worker in workers:
                    worker.start()
                barrier.wait()
                started = time.perf_counter()
                for worker in workers:
                    worker.join()
                elapsed = time.perf_counter() - started
            finally:
                for shell in shells:
                    shell.close()
            row[layout] = round(count * commands / elapsed)
            row[f"{layout}_failed"] = len(errors)
            if errors:
                row[f"{layout}_error"] = errors[0][:300]
        rows.append(row)
    return rows


def _same_text(ours: str, theirs: str) -> str:
    """``same``, or the smallest thing to overlook for the texts to be equal, or ``output``."""
    if ours == theirs:
        return "same"
    if ours.rstrip("\n") == theirs.rstrip("\n"):
        return "final_newline"

    def words(text: str) -> list[list[str]]:
        return [line.split() for line in text.split("\n") if line.strip()]

    if words(ours) == words(theirs):
        return "spacing"
    if sorted(words(ours)) == sorted(words(theirs)):
        return "order"
    ours, theirs = ours.replace("/workspace/", ""), theirs.replace("/workspace/", "")
    return "paths" if sorted(words(ours)) == sorted(words(theirs)) else "output"


def classify(virtual: Outcome, computer: Outcome, virtual_files: dict[str, str], computer_files: dict[str, str]) -> str:
    """How two runs of one command differ; the first that applies.

    ``vfs_fails`` / ``local_fails``: only that side exited non-zero. ``files``: other files
    or contents afterwards. ``message``: the same effect, reported in a line where the real
    command is silent. ``output``: other text. ``exit_code``: both failed,
    with another number. ``paths``: full paths where the other has relative ones (order and spacing may
    differ as well). ``order``, ``spacing``, ``final_newline``: the same text but for that.
    """
    if (virtual.exit_code == 0) != (computer.exit_code == 0):
        return "vfs_fails" if virtual.exit_code else "local_fails"
    if virtual_files != computer_files:
        return "files"
    if virtual.stdout and not computer.stdout and virtual.exit_code == 0:
        return "message"
    text = _same_text(virtual.stdout, computer.stdout)
    if text != "output" and virtual.exit_code != computer.exit_code:
        return "exit_code"
    return text


@contextmanager
def _quiet_library():
    """Failing commands are part of the comparison; the library logs each at ERROR."""
    logger = logging.getLogger("iruka_vfs")
    level = logger.level
    logger.setLevel(logging.CRITICAL)
    try:
        yield
    finally:
        logger.setLevel(level)


def compare_behaviour(cases: Iterable[ParityCase] = PARITY_CASES) -> list[dict[str, Any]]:
    """Run each parity case once on both sides, on fresh files, and compare the results."""
    rows = []
    with _quiet_library():
        for case in cases:
            virtual, computer = VirtualShell(PARITY_FILES), LocalShell(PARITY_FILES)
            try:
                command = case.command if computer.has_gnu_sed() else case.bsd_command or case.command
                ours, theirs = virtual.execute(case.command), computer.execute(command)
                missing = theirs.exit_code == 127 and not case.by_design
                verdict = "not_installed" if missing else classify(ours, theirs, virtual.files(), computer.files())
            finally:
                virtual.close()
                computer.close()
            rows.append(
                {
                    "id": case.id,
                    "command": case.command,
                    "verdict": verdict,
                    "by_design": case.by_design,
                    "vfs": asdict(ours),
                    "bash": asdict(theirs),
                }
            )
    return rows
