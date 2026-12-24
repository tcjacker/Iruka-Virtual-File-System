"""The report as Markdown."""
from __future__ import annotations

from collections import Counter
from typing import Any

# Differences a pipeline or a script would not notice, or that only add information.
COSMETIC = ("final_newline", "spacing", "order", "message", "paths")
MEANING = {
    "same": "the same output, exit code and files",
    "final_newline": "the same but for the newline at the end of the output",
    "spacing": "the same words, other column padding",
    "order": "the same lines in another order",
    "message": "the same effect; the virtual shell reports it where the real command is silent",
    "paths": "full paths where the real command repeats the path as it was typed",
    "output": "other output",
    "exit_code": "both fail, with another exit code",
    "files": "other files afterwards",
    "vfs_fails": "only the virtual shell fails",
    "local_fails": "only the real command fails",
    "not_installed": "the program is missing on this computer, so nothing was compared",
}


def verdict_groups(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    groups: dict[str, list[dict[str, Any]]] = {"same": [], "cosmetic": [], "by_design": [], "different": [], "not_compared": []}
    for row in rows:
        if row["verdict"] == "same":
            group = "same"
        elif row["verdict"] == "not_installed":
            group = "not_compared"
        elif row["by_design"]:
            group = "by_design"
        else:
            group = "cosmetic" if row["verdict"] in COSMETIC else "different"
        groups[group].append(row)
    return groups


def _code(text: str, limit: int = 90) -> str:
    shown = text.replace("\n", "⏎")
    shown = shown if len(shown) <= limit else shown[: limit - 1] + "…"
    fence = "``" if "`" in shown else "`"
    pad = " " if "`" in shown else ""
    return f"{fence}{pad}{shown}{pad}{fence}".replace("|", "\\|")


def _table(header: list[str], rows: list[list[Any]], left: int = 1) -> list[str]:
    align = ["---"] * left + ["---:"] * (len(header) - left)
    return ["| " + " | ".join(str(cell) for cell in row) + " |" for row in (header, align, *rows)]


def _ratio(vfs: float, other: float) -> str:
    return f"{other / vfs:.1f}×" if vfs else ""


def _shown(outcome: dict[str, Any]) -> str:
    text = outcome["stdout"] or outcome["stderr"]
    return f"exit {outcome['exit_code']}" + (f", {_code(text, 100)}" if text else ", no output")


def to_markdown(report: dict[str, Any]) -> str:
    settings = report["settings"]
    lines = [
        "# Performance benchmark",
        "",
        f"- Computer: {report['computer']}",
        f"- Commit: {report['commit'] or 'unknown'}",
        f"- Virtual shell: in-process store, no Redis or database server, guidance `{settings['guidance']}`",
        f"- {settings['repeats']} repetitions per number; times are milliseconds",
    ]
    if rows := report.get("speed"):
        local = "bash" in rows[0]
        header = ["Command", "VFS median", "VFS p95"]
        if local:
            header += ["new bash median", "p95", "vs VFS", "open bash median", "p95", "vs VFS"]
        body = []
        for row in rows:
            cells = [f"{row['id']}<br>{_code(row['command'], 60)}", row["vfs"]["median_ms"], row["vfs"]["p95_ms"]]
            for side in ("bash", "session") if local else ():
                cells += [row[side]["median_ms"], row[side]["p95_ms"], _ratio(row["vfs"]["median_ms"], row[side]["median_ms"])]
            body.append(cells)
        lines += ["", f"## The same command on both sides ({settings['documents']} documents)", ""]
        if local:
            lines += [
                "*New bash* starts `bash -c` for each command, as a coding agent's shell tool does; *open bash* "
                "keeps one shell running. \"vs VFS\" above 1× means the virtual shell was faster.",
                "",
            ]
        lines += _table(header, body)
    if scaling := report.get("scaling"):
        sizes = [entry["documents"] for entry in scaling]
        local = "bash" in scaling[0]["commands"][0]
        header = ["Command", *(f"VFS, {size}" for size in sizes)]
        if local:
            header += [f"new bash, {size}" for size in sizes]
        body = []
        for index, row in enumerate(scaling[0]["commands"]):
            cells = [row["id"]]
            for side in ("vfs", "bash") if local else ("vfs",):
                cells += [entry["commands"][index][side]["median_ms"] for entry in scaling]
            body.append(cells)
        lines += ["", "## Larger workspaces (median, by number of documents)", "", *_table(header, body)]
        names = list(scaling[0]["host_api"])
        lines += ["", "## Host calls (median, by number of documents)", ""]
        lines += _table(
            ["Call", *(str(size) for size in sizes)],
            [[name, *(entry["host_api"][name]["median_ms"] for entry in scaling)] for name in names],
        )
    if concurrency := report.get("concurrency"):
        lines += ["", "## Threads (commands per second, one write in five)", ""]
        lines += _table(
            ["Threads", "All on one workspace", "failed", "A workspace each", "failed"],
            [
                [row["threads"], row["one_workspace"], row["one_workspace_failed"], row["own_workspaces"], row["own_workspaces_failed"]]
                for row in concurrency
            ],
        )
        errors = sorted({row[key] for row in concurrency for key in row if key.endswith("_error")})
        lines += ["", *(f"- Error: {_code(error, 200)}" for error in errors)] if errors else []
    if parity := report.get("parity"):
        groups = verdict_groups(parity)
        counts = Counter(row["verdict"] for row in parity)
        lines += [
            "",
            f"## The same behaviour? ({len(parity)} commands)",
            "",
            f"{len(groups['same'])} the same, {len(groups['cosmetic'])} cosmetic, {len(groups['by_design'])} different "
            f"by design, {len(groups['different'])} different otherwise, {len(groups['not_compared'])} not compared.",
            "",
            *_table(["Result", "Commands", "Meaning"], [[f"`{name}`", counts[name], text] for name, text in MEANING.items() if counts[name]], left=3),
        ]
        for group, title in (("different", "Different otherwise"), ("by_design", "Different by design"), ("cosmetic", "Cosmetic")):
            if not groups[group]:
                continue
            header = ["Command", "Result", "Virtual shell", "Computer"] + (["Why"] if group == "by_design" else [])
            body = [
                [_code(row["command"]), f"`{row['verdict']}`", _shown(row["vfs"]), _shown(row["bash"])]
                + ([row["by_design"].replace("|", "\\|")] if group == "by_design" else [])
                for row in groups[group]
            ]
            lines += ["", f"### {title}", "", *_table(header, body, left=len(header))]
    return "\n".join(lines) + "\n"
