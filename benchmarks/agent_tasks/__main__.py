from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from benchmarks.agent_tasks.providers import (
    OPENAI_COMPATIBLE_PRESETS,
    AnthropicProvider,
    OpenAICompatibleProvider,
    OpenAIResponsesProvider,
    ProviderError,
    ScriptedProvider,
)
from benchmarks.agent_tasks.report import summarise, to_markdown
from benchmarks.agent_tasks.runner import RunResult, run_suite
from benchmarks.agent_tasks.tasks import TASKS

SUITES = ("core", "mcpmark", "mcpmark-easy", "mcpmark-standard")


def suite_tasks(suite: str) -> list:
    """The tasks of a suite. The MCPMark ones need their data; see mcpmark.py."""
    if suite == "core":
        return list(TASKS)
    from benchmarks.agent_tasks.mcpmark import load_tasks

    _, _, level = suite.partition("-")
    return [task for task in load_tasks() if not level or task.category == f"mcpmark {level}"]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m benchmarks.agent_tasks",
        description="Let a model solve file tasks through the virtual shell and score the result.",
    )
    parser.add_argument(
        "--provider",
        choices=["reference", "anthropic", "openai", "openai-compatible", *OPENAI_COMPATIBLE_PRESETS],
        default="reference",
        help="reference replays the built-in solutions and calls no model",
    )
    parser.add_argument("--model", default="", help="model id as the provider names it")
    parser.add_argument("--base-url", default="", help="for openai-compatible: the URL before /chat/completions")
    parser.add_argument("--api-key-env", default="", help="for openai-compatible: variable holding the key")
    parser.add_argument("--effort", default="", help="anthropic and openai: the reasoning effort, as the provider names its levels")
    parser.add_argument(
        "--suite", choices=SUITES, default="core",
        help="core: this repository's own tasks; mcpmark: the 40 filesystem tasks of MCPMark, or only one level",
    )
    parser.add_argument("--tasks", default="", help="comma-separated task ids (default: all)")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--guidance", choices=["full", "compact"], default="full")
    parser.add_argument("--max-turns", type=int, default=30)
    parser.add_argument("--out", default="benchmark_reports", help="directory for the JSON and Markdown report")
    parser.add_argument("--list", action="store_true", help="list the tasks and exit")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        available = suite_tasks(args.suite)
    except RuntimeError as exc:
        print(exc, file=sys.stderr)
        return 2
    if args.list:
        for task in available:
            print(f"{task.id:18} {task.category:16} {task.prompt.splitlines()[0][:80]}")
        return 0
    by_id = {task.id: task for task in available}
    try:
        tasks = [by_id[name.strip()] for name in args.tasks.split(",") if name.strip()] or available
    except KeyError as exc:
        print(f"unknown task {exc}; --list shows the ids", file=sys.stderr)
        return 2
    if args.provider != "reference" and not args.model:
        print("--model is required for this provider", file=sys.stderr)
        return 2

    def make_provider(task):
        if args.provider == "reference":
            return ScriptedProvider(task.reference, task.reference_answer)
        if args.provider == "anthropic":
            return AnthropicProvider(args.model, effort=args.effort or None)
        if args.provider == "openai":
            return OpenAIResponsesProvider(args.model, effort=args.effort or None)
        base_url, key_env = OPENAI_COMPATIBLE_PRESETS.get(args.provider, ("", ""))
        base_url, key_env = args.base_url or base_url, args.api_key_env or key_env
        if not base_url or not key_env:
            raise ProviderError("openai-compatible needs --base-url and --api-key-env")
        return OpenAICompatibleProvider(args.model, base_url=base_url, api_key_env=key_env)

    def show(result: RunResult) -> None:
        outcome = "clean" if result.clean else "pass" if result.passed else "error" if result.error else "FAIL"
        detail = result.error or "; ".join(result.failures[:1])
        print(
            f"{outcome:5} {result.task_id:18} commands={len(result.commands)} "
            f"failed={result.failed_commands} {result.seconds:6.1f}s {detail[:100]}",
            flush=True,
        )

    results = run_suite(
        tasks, make_provider, repeats=args.repeats, guidance=args.guidance, max_turns=args.max_turns, on_result=show
    )
    model = args.model or "reference"
    summary = summarise(results)
    print(
        f"\n{model}, {args.suite}: passed {summary['passed']}/{summary['runs']}, clean {summary['clean']}/{summary['runs']}, "
        f"failed commands {summary['failed_commands']}/{summary['commands']}"
    )
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", f"agent_tasks_{model}_{stamp}" if args.suite == "core" else f"{args.suite}_{model}_{stamp}")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    report = {
        "model": model,
        "provider": args.provider,
        "suite": args.suite,
        "guidance": args.guidance,
        "repeats": args.repeats,
        "summary": summary,
        "results": [result.to_dict() for result in results],
    }
    (out / f"{name}.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / f"{name}.md").write_text(
        to_markdown(model, results, guidance=args.guidance, repeats=args.repeats, suite=args.suite), encoding="utf-8"
    )
    print(f"report: {out / name}.md")
    return 0 if args.provider != "reference" or summary["passed"] == summary["runs"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
