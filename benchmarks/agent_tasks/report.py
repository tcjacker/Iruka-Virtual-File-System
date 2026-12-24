"""Summaries of a run: a dict for JSON, and Markdown for people."""
from __future__ import annotations

from collections import Counter
from typing import Any

from benchmarks.agent_tasks.runner import RunResult


def summarise(results: list[RunResult]) -> dict[str, Any]:
    runs = len(results)
    passed = [result for result in results if result.passed]
    commands = sum(len(result.commands) for result in results)
    failed = sum(result.failed_commands for result in results)
    kinds = Counter(record.kind for result in results for record in result.commands if record.failed)
    # Extra commands are only meaningful for runs that got there.
    extra = [len(result.commands) - result.reference_commands for result in passed]
    return {
        "runs": runs,
        "passed": len(passed),
        "pass_rate": round(len(passed) / runs, 3) if runs else 0.0,
        "clean": sum(1 for result in results if result.clean),
        "clean_rate": round(sum(1 for result in results if result.clean) / runs, 3) if runs else 0.0,
        "errors": sum(1 for result in results if result.error),
        "commands": commands,
        "failed_commands": failed,
        "failed_by_kind": dict(sorted(kinds.items())),
        "commands_per_passed_run": round(sum(len(result.commands) for result in passed) / len(passed), 2)
        if passed
        else None,
        "extra_commands_per_passed_run": round(sum(extra) / len(extra), 2) if extra else None,
        "input_tokens": sum(result.input_tokens for result in results),
        "output_tokens": sum(result.output_tokens for result in results),
        "seconds": round(sum(result.seconds for result in results), 1),
    }


def to_markdown(model: str, results: list[RunResult], *, guidance: str, repeats: int, suite: str = "core") -> str:
    summary = summarise(results)
    lines = [
        f"# Agent task benchmark: {model}",
        "",
        f"- Suite: `{suite}`",
        f"- Runs: {summary['runs']} ({repeats} per task), guidance: `{guidance}`",
        f"- Passed: {summary['passed']} / {summary['runs']} ({summary['pass_rate']:.0%})",
        f"- Clean (passed with no failed command): {summary['clean']} / {summary['runs']} "
        f"({summary['clean_rate']:.0%})",
        f"- Commands: {summary['commands']}, failed: {summary['failed_commands']} "
        f"{summary['failed_by_kind'] or ''}".rstrip(),
        f"- Commands per passed run: {summary['commands_per_passed_run']} "
        f"(reference + {summary['extra_commands_per_passed_run']})",
        f"- Tokens: {summary['input_tokens']} in, {summary['output_tokens']} out; "
        f"{summary['seconds']} s; errors: {summary['errors']}",
        "",
        "| task | category | result | commands (ref) | failed | notes |",
        "|---|---|---|---|---|---|",
    ]
    for result in results:
        outcome = "clean" if result.clean else "pass" if result.passed else "error" if result.error else "FAIL"
        notes = result.error or "; ".join(result.failures[:2])
        kinds = ", ".join(sorted({record.kind for record in result.commands if record.failed}))
        failed = f"{result.failed_commands} ({kinds})" if result.failed_commands else "0"
        lines.append(
            f"| {result.task_id} | {result.category} | {outcome} | {len(result.commands)} "
            f"({result.reference_commands}) | {failed} | {notes.replace('|', '/')[:160]} |"
        )
    return "\n".join(lines) + "\n"
