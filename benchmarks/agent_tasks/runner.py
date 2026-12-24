"""Run tasks against a provider and score them."""
from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

from benchmarks.agent_tasks.environment import TaskEnvironment, tool_result_text
from benchmarks.agent_tasks.providers import Provider, ProviderError
from benchmarks.agent_tasks.tasks import Task


@dataclass
class CommandRecord:
    command: str
    exit_code: int
    stderr: str = ""
    # For a non-zero exit: path, syntax, overwrite, edit_miss, other, or no_match (a search
    # that found nothing, which is an answer and not a failure).
    kind: str = ""

    @property
    def failed(self) -> bool:
        return self.exit_code != 0 and self.kind != "no_match"


@dataclass
class RunResult:
    task_id: str
    category: str
    model: str
    passed: bool = False
    clean: bool = False  # passed, and no command failed on the way
    failures: list[str] = field(default_factory=list)
    error: str = ""
    turns: int = 0
    commands: list[CommandRecord] = field(default_factory=list)
    reference_commands: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    seconds: float = 0.0
    answer: str = ""

    @property
    def failed_commands(self) -> int:
        return sum(1 for record in self.commands if record.failed)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["failed_commands"] = self.failed_commands
        return data


def classify_failure(command: str, result: dict[str, Any]) -> str:
    """Why a command exited non-zero, in the terms the runtime's design cares about."""
    stderr = str(result.get("stderr") or "")
    lowered = stderr.lower()
    # The exit code of a chain is that of its last command: `cat f; rg word f` with nothing found
    # is a search that matched nothing, not a failure.
    last = [part.split() for part in re.split(r"&&|\|\||[;|\n]", command) if part.strip()]
    words = last[-1] if last else []
    if not stderr.strip() and words and words[0] in ("grep", "rg", "diff", "false", "find", "test", "[") and int(result.get("exit_code") or 0) == 1:
        return "no_match"
    if "target text not found" in lowered:
        return "edit_miss"
    if "no such file" in lowered or "does not exist" in lowered or "root-level file" in lowered:
        return "path"
    if "already exists" in lowered:
        return "overwrite"
    if any(mark in lowered for mark in ("unsupported", "not supported", "parse error", "require", "missing", "usage")):
        return "syntax"
    return "other"


def run_task(task: Task, provider: Provider, *, guidance: str = "full", max_turns: int = 30) -> RunResult:
    result = RunResult(
        task_id=task.id, category=task.category, model=provider.label, reference_commands=len(task.reference)
    )
    environment = TaskEnvironment(
        task.files, guidance=guidance, directories=task.directories, modified=task.modified
    )
    started = time.time()
    try:
        initial = environment.snapshot()
        turn = provider.start(task.prompt)
        while True:
            result.turns += 1
            result.input_tokens += turn.input_tokens
            result.output_tokens += turn.output_tokens
            if not turn.tool_calls:
                result.answer = turn.text.strip()
                break
            if result.turns >= max_turns:
                result.error = f"no final answer within {max_turns} turns"
                break
            outputs: list[tuple[str, str]] = []
            for call in turn.tool_calls:
                if not call.command.strip():
                    outputs.append((call.id, '{"exit_code": 2, "stderr": "bash: missing `command` argument"}'))
                    result.commands.append(CommandRecord(command="", exit_code=2, kind="syntax"))
                    continue
                executed = environment.run(call.command)
                exit_code = int(executed.get("exit_code") or 0)
                result.commands.append(
                    CommandRecord(
                        command=call.command,
                        exit_code=exit_code,
                        stderr=str(executed.get("stderr") or "")[:400] if exit_code else "",
                        kind=classify_failure(call.command, executed) if exit_code else "",
                    )
                )
                outputs.append((call.id, tool_result_text(executed, guidance=guidance)))
            turn = provider.reply(outputs)
        # Scored even after an error: a run that hit the turn limit may still have done the work.
        result.failures = task.check(environment.snapshot(), result.answer, initial)
    except ProviderError as exc:
        result.error = str(exc)
    finally:
        result.seconds = round(time.time() - started, 2)
        environment.close()
    result.passed = not result.error and not result.failures
    result.clean = result.passed and result.failed_commands == 0
    return result


def run_suite(
    tasks: list[Task],
    make_provider: Callable[[Task], Provider],
    *,
    repeats: int = 1,
    guidance: str = "full",
    max_turns: int = 30,
    on_result: Callable[[RunResult], None] | None = None,
) -> list[RunResult]:
    results = []
    for _ in range(repeats):
        for task in tasks:
            try:
                provider = make_provider(task)
            except ProviderError as exc:
                outcome = RunResult(task_id=task.id, category=task.category, model="?", error=str(exc))
            else:
                outcome = run_task(task, provider, guidance=guidance, max_turns=max_turns)
            results.append(outcome)
            if on_result:
                on_result(outcome)
    return results
