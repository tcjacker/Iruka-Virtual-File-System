from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from benchmarks.performance.measure import compare_behaviour, measure_commands, measure_concurrency, measure_host_api
from benchmarks.performance.report import to_markdown, verdict_groups

PARTS = ("speed", "scaling", "concurrency", "parity")


def _numbers(text: str) -> list[int]:
    numbers = [int(part) for part in text.split(",") if part.strip()]
    if not numbers or min(numbers) < 1:
        raise argparse.ArgumentTypeError("expected positive numbers separated by commas")
    return numbers


def _parts(text: str) -> list[str]:
    parts = [part.strip() for part in text.split(",") if part.strip()]
    if unknown := set(parts) - set(PARTS):
        raise argparse.ArgumentTypeError(f"unknown part {', '.join(sorted(unknown))}; choose from {', '.join(PARTS)}")
    return parts


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m benchmarks.performance",
        description="Time the virtual shell and compare it with bash on this computer. Calls no model.",
    )
    parser.add_argument("--parts", type=_parts, default=list(PARTS), help=f"comma-separated, from: {', '.join(PARTS)}")
    parser.add_argument("--documents", type=int, default=500, help="files of about 2 KB for the speed part (default 500)")
    parser.add_argument("--sizes", type=_numbers, default=[50, 500, 2000], help="documents for the scaling part")
    parser.add_argument("--threads", type=_numbers, default=[1, 4, 8], help="threads for the concurrency part")
    parser.add_argument("--repeats", type=int, default=30)
    parser.add_argument("--guidance", choices=["full", "compact"], default="full")
    parser.add_argument("--no-local", action="store_true", help="run nothing on the computer; leaves the parity part out")
    parser.add_argument("--out", default="benchmark_reports", help="directory for the JSON and Markdown report")
    args = parser.parse_args(argv)
    if args.documents < 20 or min(args.sizes) < 20:
        parser.error("the commands need at least 20 documents")
    if args.repeats < 1:
        parser.error("--repeats must be at least 1")
    return args


def _commit() -> str:
    """The commit measured, marked when the checkout has other changes."""
    try:
        return subprocess.run(
            ["git", "describe", "--always", "--dirty"],
            cwd=Path(__file__).parent, capture_output=True, text=True, check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    local = not args.no_local
    if local and os.name != "posix":
        print("no bash to compare with here; use --no-local", file=sys.stderr)
        return 2
    report: dict[str, Any] = {
        "computer": f"{platform.platform()}, {platform.machine()}, {os.cpu_count()} cores, Python {platform.python_version()}",
        "commit": _commit(),
        "settings": {"documents": args.documents, "repeats": args.repeats, "guidance": args.guidance},
    }
    if "speed" in args.parts:
        print("speed ...", flush=True)
        report["speed"] = measure_commands(args.documents, args.repeats, guidance=args.guidance, local=local)
        for row in report["speed"]:
            bash = f"  bash {row['bash']['median_ms']:8.2f}  open bash {row['session']['median_ms']:8.2f}" if local else ""
            print(f"  {row['id']:22} vfs {row['vfs']['median_ms']:8.2f}{bash}  ms")
    if "scaling" in args.parts:
        report["scaling"] = []
        for size in args.sizes:
            print(f"scaling, {size} documents ...", flush=True)
            report["scaling"].append(
                {
                    "documents": size,
                    "commands": measure_commands(size, args.repeats, guidance=args.guidance, local=local, only_scaling=True),
                    "host_api": measure_host_api(size, args.repeats, guidance=args.guidance),
                }
            )
    if "concurrency" in args.parts:
        print("concurrency ...", flush=True)
        report["concurrency"] = measure_concurrency(200, args.repeats * 5, args.threads)
    if "parity" in args.parts and local:
        print("parity ...", flush=True)
        report["parity"] = compare_behaviour()
        print("  " + ", ".join(f"{name}: {len(rows)}" for name, rows in verdict_groups(report["parity"]).items()))

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    name = f"performance_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    (out / f"{name}.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / f"{name}.md").write_text(to_markdown(report), encoding="utf-8")
    print(f"report: {out / name}.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
