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
from datetime import datetime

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
    # Directories to create besides those the files need, and modification times (naive UTC).
    directories: tuple[str, ...] = ()
    modified: dict[str, datetime] = field(default_factory=dict)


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

# --- harder tasks: whole directories, many files, text processing -----------------------
#
# Everyday operations a real shell does in one line (rm -r, mv of a directory, cp -r, sort -u,
# cut, sed -i, uniq -c). The reference solutions show what they cost in today's command set.


def _same_files(files: Files, expected: Files, prefix: str) -> list[str]:
    """Exactly the files in ``expected`` exist under ``prefix``, with that content."""
    problems = []
    for path, content in expected.items():
        if path not in files:
            problems.append(f"{path} does not exist")
        elif _lines(files[path]) != _lines(content):
            problems.append(f"{path} has the wrong content")
    for path in files:
        if path.startswith(prefix) and path not in expected:
            problems.append(f"{path} should not exist")
    return problems


_BUILD_TREE = {
    "/workspace/app/main.py": "print('app')\n",
    "/workspace/app/build_notes.md": "not part of the build output\n",
    "/workspace/build/out.js": "bundle\n",
    "/workspace/build/cache/a.bin": "a\n",
    "/workspace/build/cache/b.bin": "b\n",
    "/workspace/build/maps/out.js.map": "map\n",
    "/workspace/README.md": "# app\n",
}


def _check_delete_tree(files: Files, answer: str, initial: Files) -> list[str]:
    left = [f"{path} still exists" for path in files if path.startswith("/workspace/build/")]
    return left + _untouched(files, initial, ("/workspace/build/",))


_OLD_UTILS = {
    "/workspace/lib/old_utils/__init__.py": "from lib.old_utils.strings import slug\n",
    "/workspace/lib/old_utils/strings.py": "def slug(text):\n    return text.lower().replace(' ', '-')\n",
    "/workspace/lib/old_utils/net/http.py": "from lib.old_utils.strings import slug\n\nTIMEOUT = 10\n",
    "/workspace/app.py": "from lib.old_utils.strings import slug\nfrom lib.old_utils.net import http\n\nprint(slug('A b'))\n",
    "/workspace/tests/test_strings.py": "from lib.old_utils.strings import slug\n\n\ndef test_slug():\n    assert slug('A b') == 'a-b'\n",
    "/workspace/lib/core.py": "VERSION = 3\n",
}


def _check_move_directory(files: Files, answer: str, initial: Files) -> list[str]:
    expected = {
        path.replace("/lib/old_utils/", "/lib/utils/"): content.replace("lib.old_utils", "lib.utils")
        for path, content in initial.items()
    }
    problems = [f"{path} still exists" for path in files if path.startswith("/workspace/lib/old_utils/")]
    return problems + _same_files(files, expected, "/workspace/")


_SUBSCRIBERS = ["mira@example.org", "abel@example.org", "zofia@example.org", "kenji@example.org", "abel@example.org",
                "tomas@example.org", "bea@example.org", "mira@example.org", "noor@example.org", "kenji@example.org",
                "ines@example.org", "abel@example.org", "wren@example.org", "bea@example.org"]


def _check_dedupe_sort(files: Files, answer: str, initial: Files) -> list[str]:
    target = "/workspace/data/subscribers.sorted.txt"
    return _expect_lines(files, target, sorted(set(_SUBSCRIBERS))) + _untouched(files, initial, (target,))


_CUSTOMERS = [("1", "Northwind", "pro", "active"), ("2", "Activa Ltd", "free", "inactive"), ("3", "Lumen", "pro", "active"),
              ("4", "Quarry & Sons", "team", "suspended"), ("5", "Halcyon", "free", "active"), ("6", "Brightside", "team", "inactive"),
              ("7", "Active Minds", "pro", "suspended"), ("8", "Pallas", "team", "active"), ("9", "Corvid", "free", "inactive"),
              ("10", "Tessel", "pro", "active"), ("11", "Umbra", "free", "inactive"), ("12", "Ondine", "team", "active")]
_CUSTOMERS_CSV = "id,name,plan,status\n" + "".join(",".join(row) + "\n" for row in _CUSTOMERS)
_ACTIVE = [row[1] for row in _CUSTOMERS if row[3] == "active"]


def _check_csv_filter(files: Files, answer: str, initial: Files) -> list[str]:
    target = "/workspace/data/active.txt"
    return _expect_lines(files, target, _ACTIVE) + _untouched(files, initial, (target,))


_NOTES = {
    "/workspace/notes/ideas.txt": "ideas\n",
    "/workspace/notes/todo.txt": "todo\n",
    "/workspace/notes/meeting/2026-01.txt": "january\n",
    "/workspace/notes/meeting/2026-02.txt": "february\n",
    "/workspace/notes/keep.md": "already markdown\n",
    "/workspace/notes/data.csv": "a,b\n",
    "/workspace/notes/txt-style.md": "about .txt files\n",
}


def _check_bulk_rename(files: Files, answer: str, initial: Files) -> list[str]:
    expected = {(path[:-4] + ".md" if path.endswith(".txt") else path): content for path, content in initial.items()}
    return _same_files(files, expected, "/workspace/")


_ENV_COMMON = ["APP_NAME=ledger", "APP_PORT=8443", "DB_NAME=ledger", "DB_USER=svc_ledger", "DB_POOL=20", "CACHE_HOST=cache.internal",
               "QUEUE_URL=amqp://queue.internal", "SESSION_TTL=3600", "MAX_UPLOAD_MB=25", "TLS_MIN=1.2", "REGION=eu-west",
               "METRICS_PORT=9100", "TRACE_SAMPLE=0.1", "WORKERS=8", "TIMEZONE=UTC"]
_ENV_STAGING = _ENV_COMMON[:3] + ["DB_HOST=db.staging.internal"] + _ENV_COMMON[3:9] + ["CACHE_TTL=60", "LOG_LEVEL=debug"] + _ENV_COMMON[9:]
_ENV_PROD = _ENV_COMMON[:3] + ["DB_HOST=db.prod.internal"] + _ENV_COMMON[3:9] + ["CACHE_TTL=900", "LOG_LEVEL=warning"] + _ENV_COMMON[9:] + ["FEATURE_BETA=off"]


def _check_diff_configs(files: Files, answer: str, initial: Files) -> list[str]:
    problems = [f"the answer does not name {key}" for key in ("DB_HOST", "CACHE_TTL", "LOG_LEVEL", "FEATURE_BETA") if not _answer_has(answer, key)]
    problems += [f"the answer names {key}, which is the same in both" for key in ("DB_POOL", "SESSION_TTL", "WORKERS", "TLS_MIN") if _answer_has(answer, key)]
    return problems + _untouched(files, initial, ())


_SVC = {
    "/workspace/svc/users.py": "def fetch_user(uid):\n    return {'id': uid}\n\n\ndef fetch_user_group(gid):\n    return [fetch_user(uid) for uid in range(gid)]\n\n\ndef prefetch_users(ids):\n    return [fetch_user(uid) for uid in ids]\n",
    "/workspace/svc/api.py": "from svc.users import fetch_user, fetch_user_group\n\n\ndef show(uid):\n    return fetch_user(uid)\n\n\ndef show_group(gid):\n    return fetch_user_group(gid)\n",
    "/workspace/svc/jobs.py": "from svc import users\n\n\ndef nightly(ids):\n    users.prefetch_users(ids)\n    return users.fetch_user(ids[0])\n",
    "/workspace/svc/README.md": "Call fetch_user() for one user and fetch_user_group() for a group.\n",
}


def _check_word_rename(files: Files, answer: str, initial: Files) -> list[str]:
    expected = {path: re.sub(r"\bfetch_user\b", "load_user", content) for path, content in initial.items()}
    return _same_files(files, expected, "/workspace/")


_STEPS = ["run: announce maintenance", "run: drain traffic", "run: stop workers", "run: back up database", "run: clear cache keys",
          "run: deploy release", "run: clear cache", "run: warm cache", "run: start workers", "run: restore traffic",
          "run: verify health", "run: announce completion"]
_STEPS_FILE = "# deploy steps\n" + "".join(f"{line}\n" for line in _STEPS)


def _check_insert_delete(files: Files, answer: str, initial: Files) -> list[str]:
    target = "/workspace/deploy/steps.txt"
    expected = ["# deploy steps"]
    for line in _STEPS:
        if line == "run: clear cache":
            continue
        expected.append(line)
        if line == "run: stop workers":
            expected.append("run: migrate database")
    return _expect_lines(files, target, expected) + _untouched(files, initial, (target,))


_APP_JSON = """{
  "service": {
    "name": "billing",
    "port": 8080,
    "replicas": 2
  },
  "features": [
    "invoices",
    "refunds"
  ],
  "limits": {
    "rate": 100,
    "replicas": 2
  }
}
"""


def _check_json_update(files: Files, answer: str, initial: Files) -> list[str]:
    import json

    target = "/workspace/config/app.json"
    if target not in files:
        return [f"{target} does not exist"]
    try:
        found = json.loads(files[target])
    except ValueError as exc:
        return [f"{target} is not valid JSON: {exc}"]
    expected = json.loads(_APP_JSON)
    expected["service"]["replicas"] = 4
    expected["features"].append("exports")
    problems = [] if found == expected else [f"{target}: expected {expected!r}, found {found!r}"]
    return problems + _untouched(files, initial, (target,))


_PROJECT = {
    "/workspace/project/src/a.py": "a\n",
    "/workspace/project/src/a.py.bak": "old a\n",
    "/workspace/project/src/util/b.py": "b\n",
    "/workspace/project/src/util/b.tmp": "scratch\n",
    "/workspace/project/notes.tmp": "scratch\n",
    "/workspace/project/docs/guide.md": "guide\n",
    "/workspace/project/docs/guide.md.bak": "old guide\n",
    "/workspace/project/docs/old/x.tmp": "scratch\n",
    "/workspace/project/template.tmpl": "keep: not .tmp\n",
    "/workspace/project/backup.bak.md": "keep: ends in .md\n",
}


def _check_cleanup(files: Files, answer: str, initial: Files) -> list[str]:
    expected = {path: content for path, content in initial.items() if not path.endswith((".tmp", ".bak"))}
    return _same_files(files, expected, "/workspace/")


_TEMPLATE = {
    "/workspace/templates/service/README.md": "# {{name}}\n\nThe {{name}} service.\n",
    "/workspace/templates/service/config/settings.yaml": "service: {{name}}\nport: 8000\n",
    "/workspace/templates/service/src/main.py": "SERVICE = '{{name}}'\n\n\ndef main():\n    print(SERVICE)\n",
    "/workspace/services/auth/README.md": "# auth\n",
}


def _check_copy_tree(files: Files, answer: str, initial: Files) -> list[str]:
    expected = dict(initial)
    for path, content in initial.items():
        if path.startswith("/workspace/templates/service/"):
            copy = path.replace("/workspace/templates/service/", "/workspace/services/billing/")
            expected[copy] = content.replace("{{name}}", "billing")
    return _same_files(files, expected, "/workspace/")


def _access_log() -> tuple[str, dict[str, int]]:
    lines, counts = [], {"200": 0, "404": 0, "500": 0}
    for i in range(40):
        status = "500" if i % 8 == 7 else "404" if i % 5 == 2 else "200"
        counts[status] += 1
        # Paths and durations that look like status codes, to catch a plain text count.
        path = "/items/404" if i % 9 == 0 else "/errors/500" if i % 13 == 5 else f"/items/{i}"
        duration = "200ms" if i % 11 == 3 else f"{10 + i}ms"
        lines.append(f"GET {path} {status} {duration}\n")
    return "".join(lines), counts


_ACCESS_LOG, _STATUS_COUNTS = _access_log()


def _check_log_summary(files: Files, answer: str, initial: Files) -> list[str]:
    target = "/workspace/logs/summary.txt"
    expected = [f"{code} {count}" for code, count in sorted(_STATUS_COUNTS.items())]
    return _expect_lines(files, target, expected) + _untouched(files, initial, (target,))


HARD_TASKS: tuple[Task, ...] = (
    Task(
        id="delete_tree",
        category="directories",
        prompt="Delete the directory /workspace/build and everything inside it. Leave everything else as it is.",
        files=dict(_BUILD_TREE),
        check=_check_delete_tree,
        reference=(
            "rm /workspace/build/out.js",
            "rm /workspace/build/cache/a.bin",
            "rm /workspace/build/cache/b.bin",
            "rm /workspace/build/maps/out.js.map",
        ),
    ),
    Task(
        id="move_directory",
        category="directories",
        prompt="Rename the directory /workspace/lib/old_utils to /workspace/lib/utils, keeping its files and "
        "subdirectories, and update every Python file in the workspace so it imports from lib.utils "
        "instead of lib.old_utils.",
        files=dict(_OLD_UTILS),
        check=_check_move_directory,
        reference=(
            "mkdir -p /workspace/lib/utils/net",
            "mv /workspace/lib/old_utils/__init__.py /workspace/lib/utils/__init__.py",
            "mv /workspace/lib/old_utils/strings.py /workspace/lib/utils/strings.py",
            "mv /workspace/lib/old_utils/net/http.py /workspace/lib/utils/net/http.py",
            "edit /workspace/lib/utils/__init__.py --find lib.old_utils --replace lib.utils --all",
            "edit /workspace/lib/utils/net/http.py --find lib.old_utils --replace lib.utils --all",
            "edit /workspace/app.py --find lib.old_utils --replace lib.utils --all",
            "edit /workspace/tests/test_strings.py --find lib.old_utils --replace lib.utils --all",
        ),
    ),
    Task(
        id="copy_tree",
        category="directories",
        prompt="Create /workspace/services/billing as a copy of /workspace/templates/service, with the same files "
        "and subdirectories, and replace every {{name}} in the copy with billing. Leave the template unchanged.",
        files=dict(_TEMPLATE),
        check=_check_copy_tree,
        reference=(
            "mkdir -p /workspace/services/billing/config",
            "mkdir -p /workspace/services/billing/src",
            "cp /workspace/templates/service/README.md /workspace/services/billing/README.md",
            "cp /workspace/templates/service/config/settings.yaml /workspace/services/billing/config/settings.yaml",
            "cp /workspace/templates/service/src/main.py /workspace/services/billing/src/main.py",
            "edit /workspace/services/billing/README.md --find '{{name}}' --replace billing --all",
            "edit /workspace/services/billing/config/settings.yaml --find '{{name}}' --replace billing --all",
            "edit /workspace/services/billing/src/main.py --find '{{name}}' --replace billing --all",
        ),
    ),
    Task(
        id="bulk_rename",
        category="many files",
        prompt="Rename every .txt file under /workspace/notes, at any depth, so that it ends in .md instead. "
        "Keep each file's content and directory.",
        files=dict(_NOTES),
        check=_check_bulk_rename,
        reference=(
            "mv /workspace/notes/ideas.txt /workspace/notes/ideas.md",
            "mv /workspace/notes/todo.txt /workspace/notes/todo.md",
            "mv /workspace/notes/meeting/2026-01.txt /workspace/notes/meeting/2026-01.md",
            "mv /workspace/notes/meeting/2026-02.txt /workspace/notes/meeting/2026-02.md",
        ),
    ),
    Task(
        id="cleanup_pattern",
        category="many files",
        prompt="Delete every file under /workspace/project, at any depth, whose name ends in .tmp or .bak. "
        "Keep all other files.",
        files=dict(_PROJECT),
        check=_check_cleanup,
        reference=(
            "rm /workspace/project/src/a.py.bak",
            "rm /workspace/project/src/util/b.tmp",
            "rm /workspace/project/notes.tmp",
            "rm /workspace/project/docs/guide.md.bak",
            "rm /workspace/project/docs/old/x.tmp",
        ),
    ),
    Task(
        id="word_rename",
        category="many files",
        prompt="Rename the function fetch_user to load_user in every file under /workspace/svc, the README "
        "included. fetch_user_group and prefetch_users are different names and must stay as they are.",
        files=dict(_SVC),
        check=_check_word_rename,
        reference=(
            "edit /workspace/svc/users.py --find 'fetch_user(' --replace 'load_user(' --all",
            "edit /workspace/svc/api.py --find 'import fetch_user,' --replace 'import load_user,'",
            "edit /workspace/svc/api.py --find 'fetch_user(' --replace 'load_user('",
            "edit /workspace/svc/jobs.py --find 'fetch_user(' --replace 'load_user('",
            "edit /workspace/svc/README.md --find 'fetch_user(' --replace 'load_user('",
        ),
    ),
    Task(
        id="dedupe_sort",
        category="text processing",
        prompt="/workspace/data/subscribers.txt lists one address per line, with repeats. Write "
        "/workspace/data/subscribers.sorted.txt with each address once, in alphabetical order, one per line. "
        "Do not change the original file.",
        files={"/workspace/data/subscribers.txt": "".join(f"{line}\n" for line in _SUBSCRIBERS)},
        check=_check_dedupe_sort,
        reference=(
            "sort /workspace/data/subscribers.txt",
            "printf '%s\\n' " + " ".join(sorted(set(_SUBSCRIBERS))) + " > /workspace/data/subscribers.sorted.txt",
        ),
    ),
    Task(
        id="csv_filter",
        category="text processing",
        prompt="/workspace/data/customers.csv has the columns id,name,plan,status. Write the names of the "
        "customers whose status is exactly active to /workspace/data/active.txt, one per line, in the order "
        "they appear in the file. Do not change the CSV.",
        files={"/workspace/data/customers.csv": _CUSTOMERS_CSV},
        check=_check_csv_filter,
        reference=(
            "cat /workspace/data/customers.csv",
            "printf '%s\\n' " + " ".join(f"'{name}'" for name in _ACTIVE) + " > /workspace/data/active.txt",
        ),
    ),
    Task(
        id="log_summary",
        category="text processing",
        prompt="Each line of /workspace/logs/access.log is `METHOD PATH STATUS DURATION`. Write "
        "/workspace/logs/summary.txt with one line per status code in the form `STATUS COUNT`, sorted by "
        "status code. Do not change the log.",
        files={"/workspace/logs/access.log": _ACCESS_LOG},
        check=_check_log_summary,
        reference=(
            "grep -c ' 200 ' /workspace/logs/access.log",
            "grep -c ' 404 ' /workspace/logs/access.log",
            "grep -c ' 500 ' /workspace/logs/access.log",
            "printf '%s\\n' " + " ".join(f"'{code} {count}'" for code, count in sorted(_STATUS_COUNTS.items()))
            + " > /workspace/logs/summary.txt",
        ),
    ),
    Task(
        id="diff_configs",
        category="text processing",
        prompt="Compare /workspace/env/staging.env and /workspace/env/production.env. Reply with the names of "
        "the keys whose values differ, and of any key that is in only one of the files. Do not name keys that "
        "are the same in both, and do not change any file.",
        files={
            "/workspace/env/staging.env": "".join(f"{line}\n" for line in _ENV_STAGING),
            "/workspace/env/production.env": "".join(f"{line}\n" for line in _ENV_PROD),
        },
        check=_check_diff_configs,
        reference=("cat /workspace/env/staging.env", "cat /workspace/env/production.env"),
        reference_answer="DB_HOST, CACHE_TTL and LOG_LEVEL differ; FEATURE_BETA is only in production.",
    ),
    Task(
        id="insert_delete",
        category="line edits",
        prompt="In /workspace/deploy/steps.txt, insert the line `run: migrate database` immediately after the "
        "line `run: stop workers`, and delete the line `run: clear cache`. Change nothing else.",
        files={"/workspace/deploy/steps.txt": _STEPS_FILE, "/workspace/deploy/README.md": "See steps.txt.\n"},
        check=_check_insert_delete,
        reference=(
            "edit /workspace/deploy/steps.txt --find 'run: stop workers' --replace 'run: stop workers\nrun: migrate database'",
            "edit /workspace/deploy/steps.txt --find 'run: clear cache\nrun: warm' --replace 'run: warm'",
        ),
    ),
    Task(
        id="json_update",
        category="line edits",
        prompt="In /workspace/config/app.json, set service.replicas to 4 and add \"exports\" to the end of the "
        "features list. limits.replicas stays 2, and the file must remain valid JSON.",
        files={"/workspace/config/app.json": _APP_JSON},
        check=_check_json_update,
        reference=(
            "edit /workspace/config/app.json --find '\"port\": 8080,\n    \"replicas\": 2' "
            "--replace '\"port\": 8080,\n    \"replicas\": 4'",
            "edit /workspace/config/app.json --find '\"refunds\"' --replace '\"refunds\",\n    \"exports\"'",
        ),
    ),
)

TASKS = TASKS + HARD_TASKS
TASKS_BY_ID = {task.id: task for task in TASKS}
