"""The task set.

Each task is a small workspace, an instruction, a check on the final state, and a
reference solution written in the commands the runtime supports today. The reference
solutions are run by tests/test_model_benchmark.py, so a change to the command set that
makes a task unsolvable, or its reference stale, fails the suite.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field

Files = dict[str, str]
Check = Callable[[Files, str, Files], list[str]]


@dataclass(frozen=True)
class Task:
    id: str
    category: str
    prompt: str
    files: Files
    check: Check
    reference: tuple[str, ...]
    reference_answer: str = ""
    # Paths the task is allowed to create or change; anything else must stay as it was.
    may_change: tuple[str, ...] = field(default_factory=tuple)


def _lines(text: str) -> list[str]:
    """Content as lines, ignoring trailing spaces and a missing or extra final newline."""
    return [line.rstrip() for line in text.rstrip("\n").split("\n")] if text.strip() else []


def _expect_lines(files: Files, path: str, expected: list[str]) -> list[str]:
    if path not in files:
        return [f"{path} does not exist"]
    actual = _lines(files[path])
    if actual != expected:
        return [f"{path}: expected {expected!r}, found {actual!r}"]
    return []


def _untouched(files: Files, initial: Files, allowed: tuple[str, ...]) -> list[str]:
    """Everything outside ``allowed`` (exact paths, or prefixes ending in '/') is unchanged."""

    def is_allowed(path: str) -> bool:
        return any(path == item or (item.endswith("/") and path.startswith(item)) for item in allowed)

    problems = []
    for path, content in initial.items():
        if is_allowed(path):
            continue
        if path not in files:
            problems.append(f"{path} was removed")
        elif files[path] != content:
            problems.append(f"{path} was changed")
    for path in files:
        if path not in initial and not is_allowed(path):
            problems.append(f"{path} was created")
    return problems


def _answer_has(answer: str, token: str) -> bool:
    return re.search(rf"(?<![\w/.-]){re.escape(token)}(?![\w/-])", answer) is not None


# --- 1. path discovery ---------------------------------------------------------------

_SETTINGS = "name: {name}\nregion: eu-west\ntimeout: 30\nretries: 2\n"


def _check_locate_and_edit(files: Files, answer: str, initial: Files) -> list[str]:
    atlas = "/workspace/projects/atlas/config/settings.md"
    problems = _expect_lines(files, atlas, ["name: atlas", "region: eu-west", "timeout: 45", "retries: 2"])
    return problems + _untouched(files, initial, (atlas,))


# --- 2. the same change in several files ----------------------------------------------


def _check_rename_term(files: Files, answer: str, initial: Files) -> list[str]:
    problems = []
    docs = [path for path in initial if path.startswith("/workspace/docs/")]
    for path in docs:
        if path not in files:
            problems.append(f"{path} was removed")
            continue
        if "Project Falcon" in files[path]:
            problems.append(f"{path} still says Project Falcon")
        if files[path] != initial[path].replace("Project Falcon", "Project Osprey"):
            problems.append(f"{path} differs from the original by more than the rename")
    return problems + _untouched(files, initial, tuple(docs))


# --- 3. new file in new directories ---------------------------------------------------

_SUMMARY = ["# Q1 summary", "Revenue: 1.2M", "Churn: 3%"]


def _check_create_nested(files: Files, answer: str, initial: Files) -> list[str]:
    path = "/workspace/reports/2026/q1/summary.md"
    return _expect_lines(files, path, _SUMMARY) + _untouched(files, initial, (path,))


# --- 4. append ------------------------------------------------------------------------

_DEPLOY_LOG = "2026-02-27 deploy ok\n2026-02-28 deploy failed\n2026-03-01 deploy ok\n"


def _check_append(files: Files, answer: str, initial: Files) -> list[str]:
    path = "/workspace/logs/deploy.log"
    expected = _lines(_DEPLOY_LOG) + ["2026-03-02 deploy ok"]
    return _expect_lines(files, path, expected) + _untouched(files, initial, (path,))


# --- 5. replace a whole file ----------------------------------------------------------


def _check_overwrite(files: Files, answer: str, initial: Files) -> list[str]:
    path = "/workspace/notes/status.md"
    return _expect_lines(files, path, ["Status: green", "Owner: ops"]) + _untouched(files, initial, (path,))


# --- 6. a line range into a new file --------------------------------------------------

_CHANGELOG = "".join(f"{number:02d}. change number {number}\n" for number in range(1, 41))


def _check_extract_range(files: Files, answer: str, initial: Files) -> list[str]:
    path = "/workspace/data/excerpt.txt"
    expected = [f"{number:02d}. change number {number}" for number in range(12, 19)]
    return _expect_lines(files, path, expected) + _untouched(files, initial, (path,))


# --- 7. count, change nothing ---------------------------------------------------------

_SRC = {
    "/workspace/src/app.py": "# TODO: split this module\nimport os\n\n\ndef main():\n    pass  # TODO remove\n",
    "/workspace/src/db.py": "def connect():\n    # TODO: pooling\n    return None\n",
    "/workspace/src/util/text.py": "# TODO\n# TODO: unicode\ndef clean(value):\n    return value.strip()\n",
    "/workspace/src/util/time.py": "def now():\n    return 0\n",
    "/workspace/src/README.md": "Nothing to do here.\nTODO list lives in the tracker.\n",
    "/workspace/tests/test_app.py": "# TODO: write tests\n",
}


def _check_count(files: Files, answer: str, initial: Files) -> list[str]:
    problems = [] if _answer_has(answer, "6") else [f"the answer should be 6; got: {answer[:200]!r}"]
    return problems + _untouched(files, initial, ())


# --- 8. move and delete ---------------------------------------------------------------


def _check_reorganise(files: Files, answer: str, initial: Files) -> list[str]:
    problems = []
    for name in ("alpha.md", "beta.md", "gamma.md"):
        old, new = f"/workspace/inbox/{name}", f"/workspace/archive/2025/{name}"
        if old in files:
            problems.append(f"{old} is still in the inbox")
        if files.get(new) != initial[old]:
            problems.append(f"{new} is missing or does not have the original content")
    if "/workspace/inbox/tmp.txt" in files:
        problems.append("/workspace/inbox/tmp.txt was not deleted")
    allowed = ("/workspace/inbox/alpha.md", "/workspace/inbox/beta.md", "/workspace/inbox/gamma.md",
               "/workspace/inbox/tmp.txt", "/workspace/archive/2025/")
    return problems + _untouched(files, initial, allowed)


# --- 9. two edits in a code file ------------------------------------------------------

_RETRY_PY = '''"""Retry helpers."""
import time

BACKOFF = 1.0
MAX_BACKOFF = 30.0


def retry(func, times=3):
    """Call func until it succeeds, at most ``times`` times."""
    for attempt in range(times):
        try:
            return func()
        except Exception:
            time.sleep(min(BACKOFF * (attempt + 1), MAX_BACKOFF))
    return func()
'''


def _check_code_change(files: Files, answer: str, initial: Files) -> list[str]:
    path = "/workspace/lib/retry.py"
    expected = _RETRY_PY.replace("BACKOFF = 1.0\n", "BACKOFF = 2.0\n", 1).replace("times=3", "times=5")
    problems = _expect_lines(files, path, _lines(expected))
    return problems + _untouched(files, initial, (path,))


# --- 10. several steps read from a file -----------------------------------------------

_BRIEF = """# Release brief

Do these four things, in this order:

1. Create /workspace/out/index.md that lists the file names (names only, no directories)
   of every file in /workspace/chapters, one per line, in alphabetical order.
2. In the second chapter, replace the word DRAFT with FINAL.
3. Copy the footer template to /workspace/out/footer.md.
4. Append the line `release prepared` to /workspace/progress.log.
"""


def _check_brief(files: Files, answer: str, initial: Files) -> list[str]:
    problems = _expect_lines(
        files, "/workspace/out/index.md", ["chapter-01.md", "chapter-02.md", "chapter-03.md"]
    )
    chapter = "/workspace/chapters/chapter-02.md"
    if files.get(chapter) != initial[chapter].replace("DRAFT", "FINAL"):
        problems.append(f"{chapter}: DRAFT was not replaced by FINAL, or something else changed")
    if _lines(files.get("/workspace/out/footer.md", "")) != _lines(initial["/workspace/templates/footer.md"]):
        problems.append("/workspace/out/footer.md is not a copy of the footer template")
    problems += _expect_lines(files, "/workspace/progress.log", ["started", "release prepared"])
    allowed = ("/workspace/out/", chapter, "/workspace/progress.log")
    return problems + _untouched(files, initial, allowed)


# --- 11. copy a template and fill it in -----------------------------------------------

_INVOICE = "# Invoice\n\nCustomer: {{customer}}\nAmount due: {{amount}} EUR\n\nThank you, {{customer}}.\n"


def _check_template(files: Files, answer: str, initial: Files) -> list[str]:
    path = "/workspace/invoices/acme.md"
    expected = _INVOICE.replace("{{customer}}", "Acme Corp").replace("{{amount}}", "1,200")
    return _expect_lines(files, path, _lines(expected)) + _untouched(files, initial, (path,))


# --- 12. one key in a long file -------------------------------------------------------


def _server_conf() -> str:
    lines = []
    for number in range(1, 1201):
        if number == 311:
            lines.append("max_connections_per_host = 10")
        elif number == 874:
            lines.append("max_connections = 100")
        else:
            lines.append(f"option_{number:04d} = {number * 7 % 97}")
    return "\n".join(lines) + "\n"


_SERVER_CONF = _server_conf()


def _check_large_file(files: Files, answer: str, initial: Files) -> list[str]:
    path = "/workspace/etc/server.conf"
    expected = _SERVER_CONF.replace("max_connections = 100\n", "max_connections = 250\n")
    problems = [] if files.get(path) == expected or _lines(files.get(path, "")) == _lines(expected) else [
        f"{path}: max_connections should be 250 and nothing else may change"
    ]
    return problems + _untouched(files, initial, (path,))


# --- 13. merge two lists --------------------------------------------------------------


def _check_merge_sorted(files: Files, answer: str, initial: Files) -> list[str]:
    path = "/workspace/lists/all.txt"
    expected = sorted(_lines(initial["/workspace/lists/east.txt"]) + _lines(initial["/workspace/lists/west.txt"]))
    return _expect_lines(files, path, expected) + _untouched(files, initial, (path,))


# --- 14. find the file, answer with its path ------------------------------------------


def _check_find_clause(files: Files, answer: str, initial: Files) -> list[str]:
    path = "/workspace/contracts/2024/harbor-lease.md"
    problems = [] if path in answer else [f"the answer should name {path}; got: {answer[:200]!r}"]
    others = [other for other in initial if other.startswith("/workspace/contracts/") and other != path]
    if any(other in answer for other in others):
        problems.append("the answer names a contract that does not contain the clause")
    return problems + _untouched(files, initial, ())


TASKS: tuple[Task, ...] = (
    Task(
        id="locate_and_edit",
        category="path discovery",
        prompt="In the Atlas project's settings file, change the timeout from 30 to 45. "
        "Leave the other projects alone.",
        files={
            "/workspace/projects/atlas/config/settings.md": _SETTINGS.format(name="atlas"),
            "/workspace/projects/borealis/config/settings.md": _SETTINGS.format(name="borealis"),
            "/workspace/projects/cirrus/settings.md": _SETTINGS.format(name="cirrus"),
            "/workspace/README.md": "Three projects live under projects/.\n",
        },
        check=_check_locate_and_edit,
        reference=(
            "edit /workspace/projects/atlas/config/settings.md --find 'timeout: 30' --replace 'timeout: 45'",
        ),
    ),
    Task(
        id="rename_term",
        category="multi-file edit",
        prompt="The project was renamed. Everywhere under /workspace/docs, replace \"Project Falcon\" "
        "with \"Project Osprey\". Do not change files outside /workspace/docs.",
        files={
            "/workspace/docs/overview.md": "# Project Falcon\n\nProject Falcon ships in March.\n",
            "/workspace/docs/faq.md": "Q: Who owns Project Falcon?\nA: The platform team.\n",
            "/workspace/docs/guides/setup.md": "Clone the Project Falcon repository.\nRun make.\n"
            "Project Falcon needs Python 3.11.\n",
            "/workspace/docs/guides/style.md": "Use sentence case in headings.\n",
            "/workspace/archive/history.md": "Project Falcon started in 2023.\n",
        },
        check=_check_rename_term,
        reference=(
            "edit /workspace/docs/overview.md --find 'Project Falcon' --replace 'Project Osprey' --all",
            "edit /workspace/docs/faq.md --find 'Project Falcon' --replace 'Project Osprey' --all",
            "edit /workspace/docs/guides/setup.md --find 'Project Falcon' --replace 'Project Osprey' --all",
        ),
    ),
    Task(
        id="create_nested",
        category="create",
        prompt="Create /workspace/reports/2026/q1/summary.md with exactly these three lines:\n"
        "# Q1 summary\nRevenue: 1.2M\nChurn: 3%",
        files={"/workspace/reports/2025/q4/summary.md": "# Q4 summary\nRevenue: 1.0M\nChurn: 4%\n"},
        check=_check_create_nested,
        reference=(
            "mkdir -p /workspace/reports/2026/q1",
            "cat <<'EOF' > /workspace/reports/2026/q1/summary.md\n# Q1 summary\nRevenue: 1.2M\nChurn: 3%\nEOF",
        ),
    ),
    Task(
        id="append_line",
        category="append",
        prompt="Add the line `2026-03-02 deploy ok` to the end of the deploy log. Keep what is there.",
        files={"/workspace/logs/deploy.log": _DEPLOY_LOG, "/workspace/logs/build.log": "2026-03-01 build ok\n"},
        check=_check_append,
        reference=("echo '2026-03-02 deploy ok' >> /workspace/logs/deploy.log",),
    ),
    Task(
        id="overwrite_file",
        category="overwrite",
        prompt="Replace the whole content of /workspace/notes/status.md with these two lines:\n"
        "Status: green\nOwner: ops",
        files={
            "/workspace/notes/status.md": "Status: red\nOwner: nobody\nSince: Monday\nNotes: investigating\n",
            "/workspace/notes/todo.md": "- call ops\n",
        },
        check=_check_overwrite,
        reference=("cat <<'EOF' >| /workspace/notes/status.md\nStatus: green\nOwner: ops\nEOF",),
    ),
    Task(
        id="extract_range",
        category="read range",
        prompt="Write lines 12 to 18 (inclusive) of /workspace/data/changelog.txt to a new file "
        "/workspace/data/excerpt.txt. Do not change the changelog.",
        files={"/workspace/data/changelog.txt": _CHANGELOG},
        check=_check_extract_range,
        reference=("sed -n '12,18p' /workspace/data/changelog.txt > /workspace/data/excerpt.txt",),
    ),
    Task(
        id="count_matches",
        category="search",
        prompt="How many lines in the files under /workspace/src contain the word TODO? "
        "Reply with the number. Do not change any file.",
        files=dict(_SRC),
        check=_check_count,
        reference=("rg -c TODO /workspace/src",),
        reference_answer="6",
    ),
    Task(
        id="reorganise",
        category="move and delete",
        prompt="Move every .md file from /workspace/inbox to /workspace/archive/2025, and delete "
        "/workspace/inbox/tmp.txt. Leave the other files in the inbox where they are.",
        files={
            "/workspace/inbox/alpha.md": "alpha\n",
            "/workspace/inbox/beta.md": "beta\n",
            "/workspace/inbox/gamma.md": "gamma\n",
            "/workspace/inbox/keep.txt": "keep me\n",
            "/workspace/inbox/tmp.txt": "scratch\n",
            "/workspace/archive/2024/old.md": "old\n",
        },
        check=_check_reorganise,
        reference=(
            "mkdir -p /workspace/archive/2025",
            "mv /workspace/inbox/alpha.md /workspace/archive/2025/alpha.md",
            "mv /workspace/inbox/beta.md /workspace/archive/2025/beta.md",
            "mv /workspace/inbox/gamma.md /workspace/archive/2025/gamma.md",
            "rm /workspace/inbox/tmp.txt",
        ),
    ),
    Task(
        id="code_change",
        category="code edit",
        prompt="In /workspace/lib/retry.py, make retry() try 5 times by default instead of 3, and "
        "change BACKOFF to 2.0. Change nothing else in the file.",
        files={"/workspace/lib/retry.py": _RETRY_PY, "/workspace/lib/__init__.py": ""},
        check=_check_code_change,
        reference=(
            "edit /workspace/lib/retry.py --find 'times=3' --replace 'times=5'",
            "edit /workspace/lib/retry.py --find 'BACKOFF = 1.0' --replace 'BACKOFF = 2.0'",
        ),
    ),
    Task(
        id="follow_brief",
        category="long horizon",
        prompt="There is a brief in the workspace. Read it and do what it says.",
        files={
            "/workspace/brief.md": _BRIEF,
            "/workspace/chapters/chapter-03.md": "# Three\n\nStatus: DRAFT\n",
            "/workspace/chapters/chapter-01.md": "# One\n\nStatus: FINAL\n",
            "/workspace/chapters/chapter-02.md": "# Two\n\nStatus: DRAFT\nThis DRAFT needs a review.\n",
            "/workspace/templates/footer.md": "-- end of document --\n",
            "/workspace/templates/header.md": "-- start of document --\n",
            "/workspace/progress.log": "started\n",
        },
        check=_check_brief,
        reference=(
            "mkdir -p /workspace/out",
            "cat <<'EOF' > /workspace/out/index.md\nchapter-01.md\nchapter-02.md\nchapter-03.md\nEOF",
            "edit /workspace/chapters/chapter-02.md --find DRAFT --replace FINAL --all",
            "cp /workspace/templates/footer.md /workspace/out/footer.md",
            "echo 'release prepared' >> /workspace/progress.log",
        ),
    ),
    Task(
        id="fill_template",
        category="copy and edit",
        prompt="Make an invoice for the customer Acme Corp, amount 1,200, at /workspace/invoices/acme.md, "
        "from the invoice template. Fill in every placeholder. Do not change the template.",
        files={
            "/workspace/templates/invoice.md": _INVOICE,
            "/workspace/templates/receipt.md": "# Receipt\n\nReceived from {{customer}}.\n",
            "/workspace/invoices/globex.md": _INVOICE.replace("{{customer}}", "Globex").replace("{{amount}}", "80"),
        },
        check=_check_template,
        reference=(
            "cp /workspace/templates/invoice.md /workspace/invoices/acme.md",
            "edit /workspace/invoices/acme.md --find '{{customer}}' --replace 'Acme Corp' --all",
            "edit /workspace/invoices/acme.md --find '{{amount}}' --replace '1,200'",
        ),
    ),
    Task(
        id="large_file_key",
        category="large file",
        prompt="In /workspace/etc/server.conf, set max_connections to 250. The file is long; "
        "change only that setting.",
        files={"/workspace/etc/server.conf": _SERVER_CONF},
        check=_check_large_file,
        reference=(
            "edit /workspace/etc/server.conf --find 'max_connections = 100' --replace 'max_connections = 250'",
        ),
    ),
    Task(
        id="merge_sorted",
        category="pipeline",
        prompt="Create /workspace/lists/all.txt with every name from east.txt and west.txt in "
        "/workspace/lists, one per line, in alphabetical order.",
        files={
            "/workspace/lists/east.txt": "mira\nabel\nzofia\nkenji\n",
            "/workspace/lists/west.txt": "tomas\nbea\nnadia\n",
        },
        check=_check_merge_sorted,
        reference=("sort /workspace/lists/east.txt /workspace/lists/west.txt > /workspace/lists/all.txt",),
    ),
    Task(
        id="find_clause",
        category="search",
        prompt="One contract under /workspace/contracts contains a \"force majeure\" clause. "
        "Reply with the full path of that file. Do not change any file.",
        files={
            "/workspace/contracts/2023/office-lease.md": "Term: 3 years.\nRent is due monthly.\n",
            "/workspace/contracts/2024/harbor-lease.md": "Term: 5 years.\n"
            "Neither party is liable for delay caused by force majeure.\n",
            "/workspace/contracts/2024/cleaning.md": "Weekly cleaning. Either party may terminate.\n",
            "/workspace/contracts/2025/catering.md": "Majeure Catering Ltd provides lunch.\n",
        },
        check=_check_find_clause,
        reference=("rg -l 'force majeure' /workspace/contracts",),
        reference_answer="/workspace/contracts/2024/harbor-lease.md",
    ),
)

TASKS_BY_ID = {task.id: task for task in TASKS}
