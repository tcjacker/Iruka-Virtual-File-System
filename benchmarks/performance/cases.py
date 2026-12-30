"""The files and the commands. Everything a real shell is given comes from this module.

Commands use paths relative to the workspace root, so the same text runs on both sides.
``%i%`` is the number of the repetition and ``%f%`` a document that changes with it.
"""
from __future__ import annotations

from dataclasses import dataclass

LOG_LINES = 20_000
DOCS_PER_DIRECTORY = 20


@dataclass(frozen=True)
class SpeedCase:
    id: str
    command: str
    prepare: str = ""  # run before each repetition, not timed
    bsd_command: str = ""  # used on the computer when its sed is not GNU sed
    scales: bool = False  # also measured at every workspace size


@dataclass(frozen=True)
class ParityCase:
    id: str
    command: str
    by_design: str = ""  # why the two sides are meant to differ
    bsd_command: str = ""  # used on the computer when its sed is not GNU sed


def doc_path(index: int) -> str:
    return f"docs/d{index // DOCS_PER_DIRECTORY:03d}/f{index:05d}.md"


def speed_files(documents: int) -> dict[str, str]:
    """``documents`` files of about 2 KB, a log of about 1 MB and a CSV. Paths are relative."""
    files = {}
    for index in range(documents):
        lines = [f"# Document {index}", *(f"line {line} of document {index}, plain words" for line in range(50))]
        if index % 10 == 0:
            lines[25] = "TODO: check this paragraph"
        files[doc_path(index)] = "\n".join(lines) + "\n"
    codes = (200, 200, 200, 404, 200, 500, 200, 302)
    files["data/access.log"] = "".join(
        f"2026-01-{number % 28 + 1:02d} GET {codes[number % 8]} /page/{number % 97} {number % 1000}ms\n"
        for number in range(LOG_LINES)
    )
    files["data/people.csv"] = "id,name,status\n" + "".join(
        f"{number},person{number},{'active' if number % 3 else 'closed'}\n" for number in range(500)
    )
    files["tmp/keep.txt"] = "keep\n"
    return files


def fill(command: str, repetition: int, documents: int) -> str:
    return command.replace("%i%", str(repetition)).replace("%f%", doc_path(repetition % documents))


SPEED_CASES = (
    SpeedCase("no_op", "true", scales=True),
    SpeedCase("list_directory", "ls docs/d000"),
    SpeedCase("read_small_file", "cat %f%", scales=True),
    SpeedCase("read_line_range", "sed -n '100,140p' data/access.log"),
    SpeedCase("count_lines_1mb", "wc -l data/access.log"),
    SpeedCase("search_one_1mb_file", "grep -c ' 500 ' data/access.log"),
    SpeedCase("search_all_files", "grep -rl TODO docs", scales=True),
    SpeedCase("find_by_name", "find docs -name 'f0000*.md'", scales=True),
    SpeedCase("pipeline_1mb", "cut -d' ' -f3 data/access.log | sort | uniq -c | sort -rn"),
    SpeedCase("awk_filter", "awk -F, '$3 == \"active\" {print $2}' data/people.csv"),
    SpeedCase("write_new_file", "cat <<'EOF' > tmp/new%i%.md\n# Title\n\nSome text.\nEOF", scales=True),
    SpeedCase("append_line", "echo 'line %i%' >> tmp/keep.txt", scales=True),
    SpeedCase(
        "replace_in_file",
        "sed -i 's/plain words/PLAIN %i%/' tmp/edit%i%.md",
        prepare="cp docs/d000/f00001.md tmp/edit%i%.md",
        bsd_command="sed -i '' 's/plain words/PLAIN %i%/' tmp/edit%i%.md",
        scales=True,
    ),
    SpeedCase("copy_file", "cp %f% tmp/copy%i%.md"),
    SpeedCase("copy_directory", "cp -r docs/d000 tmp/tree%i%"),
    SpeedCase("rename_file", "mv tmp/from%i%.txt tmp/to%i%.txt", prepare="echo x > tmp/from%i%.txt"),
    SpeedCase("delete_file", "rm tmp/gone%i%.txt", prepare="echo x > tmp/gone%i%.txt"),
    SpeedCase("chain_of_five", "ls docs/d000 && head -n 3 %f% && wc -l %f% && grep -c line %f% && tail -n 2 %f%"),
)

PARITY_FILES = {
    "README.md": "# Demo\n\nSee docs/guide.md.\n",
    "docs/guide.md": "one\ntwo\nthree\nTODO four\nfive\n",
    "docs/notes.txt": "beta\nalpha\nbeta\ngamma\n",
    "docs/deep/more.md": "deep TODO\n",
    "src/app.py": "import os\n\n\ndef main():\n    return 'TODO'\n",
    "src/util.py": "def fetch_user(x):\n    return x\n",
    "data/table.csv": "id,name,amount\n1,ann,30\n2,bob,5\n3,cy,100\n",
    "data/no_newline.txt": "last line has no newline",
    "data/unicode.txt": "héllo wörld\n中文 文本\n",
    "empty.txt": "",
}

_NO_OVERWRITE = "`>` refuses an existing file, so a model cannot wipe one by accident; `>|` overwrites"
_NO_VARIABLES = "variables and $(...) are refused with a hint; the shell has no environment"
_NO_CONTROL_FLOW = "loops and conditions are refused before anything runs"
_NO_PROGRAMS = "only the built-in commands exist; no program of the computer can be started"
_WORKSPACE_ONLY = "the workspace is the whole file system; nothing outside it can be written"

PARITY_CASES = (
    # reading
    ParityCase("cat", "cat docs/guide.md"),
    ParityCase("cat_two_files", "cat data/no_newline.txt docs/notes.txt"),
    ParityCase("cat_numbered", "cat -n docs/guide.md"),
    ParityCase("cat_missing", "cat docs/missing.md"),
    ParityCase("cat_unicode", "cat data/unicode.txt"),
    ParityCase("head", "head -n 2 docs/guide.md"),
    ParityCase("head_two_files", "head -n 1 docs/guide.md docs/notes.txt"),
    ParityCase("tail", "tail -n 2 docs/guide.md"),
    ParityCase("tail_from_line", "tail -n +4 docs/guide.md"),
    ParityCase("sed_range", "sed -n '2,3p' docs/guide.md"),
    ParityCase("nl", "nl -ba docs/guide.md"),
    # listing and finding
    ParityCase("ls", "ls"),
    ParityCase("ls_directory", "ls docs"),
    ParityCase("command_ls", "command ls"),
    ParityCase("command_ls_directory", "command ls docs"),
    ParityCase("command_ls_hidden", "command ls -a docs"),
    ParityCase("command_ls_indicators", "command ls -pr"),
    ParityCase("command_ls_operands", "command ls -d src docs README.md"),
    ParityCase("ls_long", "ls -l docs", by_design="type, size, version and time instead of owner and permissions"),
    ParityCase("ls_missing", "ls nowhere"),
    ParityCase("find_files", "find docs -type f"),
    ParityCase("find_name", "find . -name '*.md'"),
    ParityCase("find_exec", "find docs -name '*.md' -exec grep -l TODO {} \\;"),
    ParityCase("find_nothing", "find docs -name '*.zip'"),
    ParityCase("glob", "ls src/*.py"),
    ParityCase("glob_no_match", "ls src/*.rb"),
    # searching
    ParityCase("grep", "grep -n TODO docs/guide.md"),
    ParityCase("grep_recursive", "grep -rn TODO docs"),
    ParityCase("grep_no_match", "grep zebra docs/guide.md"),
    ParityCase("grep_count", "grep -c a docs/notes.txt docs/guide.md"),
    ParityCase("grep_context", "grep -A1 -B1 TODO docs/guide.md"),
    ParityCase("grep_directory_plain", "grep TODO docs"),
    ParityCase("command_grep_directory", "command grep TODO docs"),
    ParityCase("command_grep_file", "command grep -H TODO docs/guide.md"),
    ParityCase("command_grep_recursive", "command grep -rn TODO docs | sort"),
    ParityCase("command_grep_skip_dirs", "command grep -d skip TODO docs src/app.py"),
    ParityCase("command_grep_stdin", "cat README.md | command grep '^$' | wc -l"),
    ParityCase("rg", "rg -n TODO docs/guide.md"),
    # text processing
    ParityCase("wc", "wc docs/guide.md"),
    ParityCase("wc_lines", "wc -l docs/guide.md docs/notes.txt"),
    ParityCase("wc_stdin", "cat docs/guide.md | wc -l"),
    ParityCase("wc_unicode", "wc -c data/unicode.txt"),
    ParityCase("sort_unique", "sort -u docs/notes.txt"),
    ParityCase("sort_numeric_key", "tail -n +2 data/table.csv | sort -t, -k3 -n"),
    ParityCase("uniq_count", "sort docs/notes.txt | uniq -c"),
    ParityCase("cut", "cut -d, -f1,3 data/table.csv"),
    ParityCase("tr", "tr a-z A-Z < docs/notes.txt"),
    ParityCase("awk_columns", "awk -F, 'NR>1 {print $3, $2}' data/table.csv"),
    ParityCase("awk_sum", "awk -F, '{s += $3} END {print s}' data/table.csv"),
    ParityCase("awk_printf", "awk -F, '{printf \"%s;\", $2}' data/table.csv"),
    ParityCase("awk_program", "awk -F, 'NR>1 {if ($3>m) {m=$3; who=$2}} END {printf \"%s %d\\n\", who, m}' data/table.csv"),
    ParityCase("grep_byte_offset", "grep -b -o TODO docs/guide.md"),
    ParityCase("diff", "diff docs/guide.md docs/notes.txt"),
    ParityCase("diff_unified", "diff -u docs/guide.md docs/notes.txt",
               by_design="the real header carries the files' modification times"),
    ParityCase("printf", "printf '%s-%d\\n' a 1 b 2"),
    # changing files
    ParityCase("write_new", "echo hello > new.txt && cat new.txt"),
    ParityCase("write_over_existing", "echo hello > README.md", by_design=_NO_OVERWRITE),
    ParityCase("write_over_forced", "echo hello >| README.md"),
    ParityCase("append", "echo six >> docs/guide.md"),
    ParityCase("append_no_newline", "echo more >> data/no_newline.txt"),
    ParityCase("write_missing_directory", "echo x > nowhere/a.txt"),
    ParityCase("heredoc", "cat <<'EOF' > docs/new.md\n$HOME `x`\nEOF"),
    ParityCase("sed_in_place", "sed -i 's/TODO/DONE/' docs/guide.md",
               bsd_command="sed -i '' 's/TODO/DONE/' docs/guide.md"),
    ParityCase("sed_to_temp", "sed 's/TODO/DONE/' docs/guide.md > t && mv t docs/guide.md"),
    ParityCase("mkdir_parents", "mkdir -p a/b/c"),
    ParityCase("mkdir_existing", "mkdir docs"),
    ParityCase("copy", "cp README.md docs/copy.md"),
    ParityCase("copy_over_existing", "cp README.md docs/guide.md",
               by_design="cp refuses an existing file, like `>`"),
    ParityCase("copy_tree", "cp -r docs backup"),
    ParityCase("move_over_existing", "mv README.md docs/guide.md"),
    ParityCase("move_directory", "mv docs papers"),
    ParityCase("remove", "rm docs/notes.txt"),
    ParityCase("remove_missing", "rm nothing.txt"),
    ParityCase("remove_directory_plain", "rm docs"),
    ParityCase("remove_tree", "rm -rf docs"),
    ParityCase("touch", "touch made.txt"),
    ParityCase("xargs", "grep -rl TODO src | xargs wc -l"),
    ParityCase("tee", "echo x | tee made.txt"),
    # shell syntax
    ParityCase("and_or", "cat missing 2>/dev/null || echo fallback"),
    ParityCase("group", "( cd docs && pwd ) && pwd"),
    ParityCase("quoted_operator", "echo 'a > b | c'"),
    ParityCase("test_file", "test -f README.md && echo yes"),
    ParityCase("pipe_status", "grep zebra README.md | wc -l"),
    ParityCase("variable", "X=1; echo $X", by_design=_NO_VARIABLES),
    ParityCase("substitution", "echo $(cat docs/notes.txt)", by_design=_NO_VARIABLES),
    ParityCase("for_loop", "for f in docs/*.md; do echo $f; done", by_design=_NO_CONTROL_FLOW),
    ParityCase("if", "if test -f README.md; then echo yes; fi", by_design=_NO_CONTROL_FLOW),
    ParityCase("program", "date +%s > /dev/null && echo ran", by_design=_NO_PROGRAMS),
    ParityCase("outside_workspace", "ls /etc > /dev/null && echo seen", by_design=_WORKSPACE_ONLY),
)
