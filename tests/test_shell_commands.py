"""The shell forms added for directories, batches of files and text processing."""
from __future__ import annotations

import unittest

from iruka_vfs.runtime import text_tools
from tests.test_workspace_converged_api import ConvergedApiTestBase as _Base

FILES = {
    "/workspace/a.txt": "b\na\nb\nc\n",
    "/workspace/b.txt": "B1\n",
    "/workspace/bare.txt": "no newline",
    "/workspace/data.csv": "id,name,score\n1,ann,30\n2,bob,7\n3,cy,30\n",
    "/workspace/src/app.py": "import os\nx = 1\n# TODO fix\n",
    "/workspace/src/util/helpers.py": "def todo_list():\n    return []\n",
    "/workspace/src/notes.md": "# Notes\ntodo later\n",
    "/workspace/tmp/one.tmp": "1\n",
    "/workspace/tmp/deep/two.tmp": "2\n",
}


class ShellCommandsTestBase(_Base):
    WORKSPACE_ID = 1700

    def _run_all(self, commands: list[str], files: dict[str, str] | None = None):
        """Run the commands in one agent session; return the results and the files afterwards."""
        type(self).WORKSPACE_ID += 1
        handle = self._handle(type(self).WORKSPACE_ID, dict(FILES if files is None else files))
        with self.SessionLocal() as db:
            with handle.agent_session(db) as shell:
                results = [shell.run(command) for command in commands]
            tree = {path: handle.read_file(db, path) for path in self._files(handle, db, "/workspace")}
        return results, tree

    def _files(self, handle, db, path: str) -> list[str]:
        found: list[str] = []
        for entry in handle.read_directory(db, path):
            if entry.endswith("/"):
                found.extend(self._files(handle, db, entry.rstrip("/")))
            else:
                try:
                    handle.read_file(db, entry)
                    found.append(entry)
                except Exception:
                    found.extend(self._files(handle, db, entry))
        return found

    def _out(self, command: str, files: dict[str, str] | None = None) -> str:
        (result,), _ = self._run_all([command], files)
        self.assertEqual((result["exit_code"], result["stderr"]), (0, ""), command)
        return result["stdout"]


class CatTest(ShellCommandsTestBase):
    def test_several_files_are_joined_without_an_extra_line(self) -> None:
        results, tree = self._run_all(
            [
                "cat /workspace/a.txt /workspace/b.txt",
                "cat /workspace/a.txt /workspace/b.txt | wc -l",
                "cat /workspace/a.txt /workspace/b.txt > /workspace/ab.txt",
                "cat /workspace/bare.txt /workspace/b.txt",
            ]
        )
        self.assertEqual(results[0]["stdout"], "b\na\nb\nc\nB1\n")
        self.assertEqual(results[1]["stdout"], "5")
        self.assertEqual(tree["/workspace/ab.txt"], "b\na\nb\nc\nB1\n")
        self.assertEqual(results[3]["stdout"], "no newlineB1\n")

    def test_output_shows_whether_the_file_ends_with_a_newline(self) -> None:
        results, tree = self._run_all(
            [
                "cat /workspace/b.txt",
                "cat /workspace/bare.txt",
                "tail -n 1 /workspace/a.txt",
                "tail -n 1 /workspace/bare.txt",
                "head -n 1 /workspace/a.txt",
                "sed -n '1,1p' /workspace/b.txt",
                "pwd && cat /workspace/b.txt",
                "cat /workspace/b.txt && pwd",
                "cat /workspace/b.txt | grep B1",
                "head -n 1 /workspace/b.txt /workspace/bare.txt",
            ]
        )
        self.assertEqual(
            [result["stdout"] for result in results],
            [
                "B1\n",
                "no newline",
                "c\n",
                "no newline",
                "b\n",
                "B1\n",
                "/workspace\nB1\n",
                "B1\n/workspace",  # only the last command's end is kept
                "B1",  # grep prints lines; those come without the final newline
                "==> /workspace/b.txt <==\nB1\n\n==> /workspace/bare.txt <==\nno newline",
            ],
        )
        self.assertEqual(tree, FILES)

    def test_head_and_tail_take_lines_from_every_file(self) -> None:
        self.assertEqual(
            self._out("cd /workspace && tail -n 1 a.txt data.csv"), "==> a.txt <==\nc\n\n==> data.csv <==\n3,cy,30\n"
        )
        self.assertEqual(self._out("head -q -n 1 /workspace/a.txt /workspace/b.txt"), "b\nB1\n")
        self.assertEqual(self._out("cat /workspace/a.txt | head -n 2"), "b\na\n")

    def test_line_numbers_and_visible_line_ends(self) -> None:
        self.assertEqual(self._out("cat -n /workspace/b.txt /workspace/bare.txt"), "     1\tB1\n     2\tno newline")
        self.assertEqual(self._out("cat -A /workspace/b.txt"), "B1$\n")
        self.assertEqual(self._out("cat -A /workspace/bare.txt"), "no newline")
        self.assertEqual(self._out("nl -ba /workspace/b.txt"), "     1\tB1")


class DirectoryCommandsTest(ShellCommandsTestBase):
    def test_rm_takes_several_paths_and_directories(self) -> None:
        results, tree = self._run_all(
            [
                "rm /workspace/a.txt /workspace/b.txt",
                "rm -rf /workspace/tmp",
                "rm -f /workspace/missing.txt",
                "mkdir /workspace/empty && rmdir /workspace/empty",
            ]
        )
        self.assertEqual([result["exit_code"] for result in results], [0, 0, 0, 0])
        self.assertEqual(results[1]["stdout"], "removed /workspace/tmp/ (2 files)")
        self.assertEqual(
            sorted(results[1]["artifacts"]["removed_paths"]), ["/workspace/tmp", "/workspace/tmp/deep/two.tmp", "/workspace/tmp/one.tmp"]
        )
        self.assertEqual(
            sorted(tree),
            ["/workspace/bare.txt", "/workspace/data.csv", "/workspace/src/app.py", "/workspace/src/notes.md", "/workspace/src/util/helpers.py"],
        )

    def test_rm_refuses_what_would_surprise(self) -> None:
        with self.assertLogs("iruka_vfs", level="ERROR"):
            results, tree = self._run_all(
                [
                    "rm /workspace/tmp",
                    "rm -rf /workspace",
                    "rm -rf /",
                    "cd /workspace/tmp/deep && rm -rf /workspace/tmp",
                    "rm /workspace/missing.txt /workspace/b.txt",
                    "rmdir /workspace/src",
                ]
            )
        self.assertEqual([result["exit_code"] for result in results], [1, 1, 1, 1, 1, 1])
        self.assertIn("Use rm -r /workspace/tmp", results[0]["stderr"])
        self.assertIn("workspace root", results[1]["stderr"])
        self.assertIn("the current directory is inside it", results[3]["stderr"])
        self.assertIn("directory not empty", results[5]["stderr"])
        # The path that exists is still removed, as rm does, and the missing one is reported.
        self.assertEqual(results[4]["stdout"], "removed /workspace/b.txt")
        self.assertEqual(len(tree), len(FILES) - 1)

    def test_mv_moves_directories_and_several_sources(self) -> None:
        results, tree = self._run_all(
            [
                "mv /workspace/tmp /workspace/scratch",
                "mv /workspace/a.txt /workspace/b.txt /workspace/src",
                "mv /workspace/src/util /workspace/scratch/",
            ]
        )
        self.assertEqual([result["exit_code"] for result in results], [0, 0, 0], [result["stderr"] for result in results])
        self.assertEqual(results[0]["stdout"], "moved /workspace/tmp/ -> /workspace/scratch/")
        self.assertEqual(
            sorted(tree),
            [
                "/workspace/bare.txt",
                "/workspace/data.csv",
                "/workspace/scratch/deep/two.tmp",
                "/workspace/scratch/one.tmp",
                "/workspace/scratch/util/helpers.py",
                "/workspace/src/a.txt",
                "/workspace/src/app.py",
                "/workspace/src/b.txt",
                "/workspace/src/notes.md",
            ],
        )

    def test_mv_refuses_a_directory_into_itself_and_several_sources_onto_a_file(self) -> None:
        with self.assertLogs("iruka_vfs", level="ERROR"):
            results, tree = self._run_all(
                ["mv /workspace/src /workspace/src/util", "mv /workspace/a.txt /workspace/b.txt /workspace/bare.txt"]
            )
        self.assertEqual([result["exit_code"] for result in results], [1, 1])
        self.assertIn("must be an existing directory", results[1]["stderr"])
        self.assertEqual(tree, FILES)

    def test_cp_copies_trees_and_never_replaces_a_file(self) -> None:
        with self.assertLogs("iruka_vfs", level="ERROR"):
            results, tree = self._run_all(
                [
                    "cp -r /workspace/src /workspace/backup",
                    "cp /workspace/a.txt /workspace/b.txt /workspace/tmp",
                    "cp /workspace/src /workspace/other",
                    "cp -r /workspace/src /workspace/src/util",
                    "cp -r /workspace/src /workspace/backup",
                    "cp -r /workspace/src/util /workspace/backup",
                ]
            )
        self.assertEqual([result["exit_code"] for result in results], [0, 0, 1, 1, 0, 1], [result["stderr"] for result in results])
        self.assertEqual(results[0]["stdout"], "copied /workspace/src/ -> /workspace/backup/ (3 files)")
        self.assertEqual(sorted(results[0]["modified_paths"]), sorted(path.replace("/src/", "/backup/") for path in FILES if "/src/" in path))
        self.assertIn("Use cp -r", results[2]["stderr"])
        self.assertIn("into itself", results[3]["stderr"])
        # An existing directory receives the source inside it; an existing file stops the copy.
        self.assertIn("/workspace/backup/src/app.py", tree)
        self.assertIn("already exists; nothing was copied", results[5]["stderr"])
        self.assertEqual(tree["/workspace/backup/util/helpers.py"], FILES["/workspace/src/util/helpers.py"])
        self.assertEqual(tree["/workspace/tmp/a.txt"], FILES["/workspace/a.txt"])

    def test_ls_takes_flags_and_several_targets(self) -> None:
        self.assertEqual(self._out("ls -R /workspace/tmp"), "/workspace/tmp:\ndeep/\none.tmp\n\n/workspace/tmp/deep:\ntwo.tmp")
        self.assertEqual(self._out("ls /workspace/tmp /workspace/a.txt"), "/workspace/a.txt\n\n/workspace/tmp:\ndeep/\none.tmp")
        self.assertEqual(self._out("ls -1a /workspace/tmp"), "deep/\none.tmp")
        self.assertEqual(self._out("ls -d /workspace/tmp"), "/workspace/tmp")


class GlobTest(ShellCommandsTestBase):
    def test_unquoted_patterns_expand_and_quoted_ones_do_not(self) -> None:
        self.assertEqual(self._out("ls /workspace/*.txt"), "/workspace/a.txt\n/workspace/b.txt\n/workspace/bare.txt")
        self.assertEqual(self._out("cd /workspace && ls ?.txt").splitlines()[-2:], ["a.txt", "b.txt"])
        self.assertEqual(
            self._out("wc -l /workspace/src/**/*.py"), "3 /workspace/src/app.py\n2 /workspace/src/util/helpers.py\n5 total"
        )
        self.assertEqual(self._out("grep -c TODO /workspace/src/*.py"), "1")
        self.assertEqual(self._out("find /workspace -name '*.tmp'"), "/workspace/tmp/deep/two.tmp\n/workspace/tmp/one.tmp")
        self.assertEqual(self._out("echo '*.txt' \"a?\""), "*.txt a?")

    def test_a_pattern_with_no_match_is_passed_on_and_rm_reports_it(self) -> None:
        with self.assertLogs("iruka_vfs", level="ERROR"):
            results, tree = self._run_all(["rm /workspace/*.zip", "rm /workspace/tmp/*.tmp /workspace/?.txt"])
        self.assertEqual(results[0]["exit_code"], 1)
        self.assertIn("*.zip", results[0]["stderr"])
        self.assertEqual(results[1]["stdout"], "removed /workspace/tmp/one.tmp\nremoved /workspace/a.txt\nremoved /workspace/b.txt")
        self.assertNotIn("/workspace/a.txt", tree)
        self.assertIn("/workspace/tmp/deep/two.tmp", tree)


class TextProcessingTest(ShellCommandsTestBase):
    def test_sort_uniq_cut_tr_wc(self) -> None:
        self.assertEqual(self._out("sort -u /workspace/a.txt"), "a\nb\nc")
        self.assertEqual(self._out("sort -r /workspace/a.txt"), "c\nb\nb\na")
        self.assertEqual(self._out("sort /workspace/a.txt | uniq -c | sort -rn"), "   2 b\n   1 c\n   1 a")
        self.assertEqual(self._out("sort -t, -k3 -n /workspace/data.csv | head -n 2"), "id,name,score\n2,bob,7\n")
        self.assertEqual(self._out("cut -d, -f2,3 /workspace/data.csv"), "name,score\nann,30\nbob,7\ncy,30")
        self.assertEqual(self._out("cut -c1-2 /workspace/b.txt"), "B1")
        self.assertEqual(self._out("tr a-z A-Z < /workspace/bare.txt"), "NO NEWLINE")
        self.assertEqual(self._out("cat /workspace/data.csv | tr -d '0-9' | head -n 2"), "id,name,score\n,ann,\n")
        self.assertEqual(self._out("wc /workspace/a.txt"), "4 4 8 /workspace/a.txt")
        self.assertEqual(self._out("wc -l /workspace/a.txt /workspace/b.txt"), "4 /workspace/a.txt\n1 /workspace/b.txt\n5 total")
        self.assertEqual(self._out("wc -w < /workspace/bare.txt"), "2")
        self.assertEqual(self._out("cut -d, -f3 /workspace/data.csv | sort | uniq -c | sort -rn | head -n 1"), "   2 30\n")

    def test_awk_covers_field_printing_and_says_what_it_cannot_do(self) -> None:
        self.assertEqual(self._out("awk -F, '{print $2}' /workspace/data.csv"), "name\nann\nbob\ncy")
        self.assertEqual(self._out("awk -F, 'NR > 1 && $3 >= 30 {print $1 \": \" $2}' /workspace/data.csv"), "1: ann\n3: cy")
        self.assertEqual(self._out("awk -F, '/bob/ {print $NF, NR}' /workspace/data.csv"), "7 3")
        self.assertEqual(self._out("awk 'END {print NR}' /workspace/a.txt"), "4")
        self.assertEqual(self._out("awk -F, 'NR > 1 {sum += $3} END {print sum}' /workspace/data.csv"), "67")
        with self.assertLogs("iruka_vfs", level="ERROR"):
            (result,), _ = self._run_all(["awk -F, '{print $3 > \"/tmp/x\"}' /workspace/data.csv"])
        self.assertEqual(result["exit_code"], 1)
        self.assertIn("awk: output to a file or command inside the program", result["stderr"])

    def test_diff_reports_differences_with_exit_code_one(self) -> None:
        results, _ = self._run_all(
            ["diff /workspace/a.txt /workspace/a.txt", "diff -u /workspace/a.txt /workspace/b.txt", "diff /workspace/a.txt /workspace/b.txt"],
        )
        self.assertEqual((results[2]["exit_code"], results[2]["stdout"]), (1, "1,4c1\n< b\n< a\n< b\n< c\n---\n> B1"))
        self.assertEqual((results[0]["exit_code"], results[0]["stdout"]), (0, ""))
        self.assertEqual((results[1]["exit_code"], results[1]["stderr"]), (1, ""))
        self.assertEqual(
            results[1]["stdout"], "--- /workspace/a.txt\n+++ /workspace/b.txt\n@@ -1,4 +1 @@\n-b\n-a\n-b\n-c\n+B1"
        )

    def test_tee_writes_what_it_passes_on(self) -> None:
        with self.assertLogs("iruka_vfs", level="ERROR"):
            results, tree = self._run_all(
                ["echo hi | tee /workspace/t.txt", "echo more | tee -a /workspace/t.txt | wc -l", "echo x | tee /workspace/a.txt"]
            )
        self.assertEqual([result["exit_code"] for result in results], [0, 0, 1])
        self.assertEqual(results[0]["stdout"], "hi\n")
        self.assertEqual(results[0]["modified_paths"], ["/workspace/t.txt"])
        self.assertEqual(tree["/workspace/t.txt"], "hi\nmore\n")
        self.assertEqual(tree["/workspace/a.txt"], FILES["/workspace/a.txt"])


class SedTest(ShellCommandsTestBase):
    def test_sed_prints_without_changing_the_file(self) -> None:
        results, tree = self._run_all(
            [
                "sed 's/b/B/' /workspace/a.txt",
                "sed -n '2p' /workspace/a.txt",
                "sed -n '/b/p' /workspace/a.txt",
                "sed '1d;$d' /workspace/a.txt",
                "sed -E 's/([a-z]+),([0-9]+)$/\\2 \\1/' /workspace/data.csv | tail -n 1",
                "cat /workspace/a.txt | sed 's|b|/|g' | head -n 1",
            ]
        )
        self.assertEqual([result["stdout"] for result in results], ["B\na\nB\nc\n", "a\n", "b\nb\n", "a\nb\n", "3,30 cy\n", "/\n"])
        self.assertEqual(tree, FILES)

    def test_sed_in_place_edits_and_reports_the_files(self) -> None:
        results, tree = self._run_all(
            [
                "sed -i 's/ann/Ann/' /workspace/data.csv",
                "sed -i '' -e '3d' /workspace/data.csv",
                "sed -i '1a inserted' /workspace/b.txt",
                "sed -i 's/todo/done/g' /workspace/src/notes.md /workspace/src/app.py",
                "sed -i 's/x/y/' /workspace/bare.txt && cat -A /workspace/bare.txt",
            ]
        )
        self.assertEqual([result["exit_code"] for result in results], [0] * 5, [result["stderr"] for result in results])
        self.assertEqual(tree["/workspace/data.csv"], "id,name,score\n1,Ann,30\n3,cy,30\n")
        self.assertEqual(tree["/workspace/b.txt"], "B1\ninserted\n")
        self.assertEqual(tree["/workspace/src/notes.md"], "# Notes\ndone later\n")
        self.assertIn("/workspace/src/notes.md", results[3]["modified_paths"])
        self.assertNotIn("/workspace/src/app.py", results[3]["modified_paths"])
        self.assertIn("no change in /workspace/src/app.py", results[3]["stdout"])
        self.assertEqual(tree["/workspace/bare.txt"], "no newline")


class CharacterClassTest(ShellCommandsTestBase):
    FILES = {"/workspace/t.txt": "a b\nab1\n-]x\n中文\n"}

    def test_named_classes_work_in_every_command_that_takes_a_pattern(self) -> None:
        for command, expected in {
            "grep -E 'a[[:space:]]b' /workspace/t.txt": "a b",
            "grep 'a[[:space:]]\\+b' /workspace/t.txt": "a b",
            "grep -n '^[^[:alpha:]]' /workspace/t.txt": "3:-]x\n4:中文",
            "grep -e '[[:digit:]]' -e '[[:punct:]]x' /workspace/t.txt": "ab1\n-]x",
            "grep '[]_[:digit:]]' /workspace/t.txt": "ab1\n-]x",
            "grep -c '[^[:print:]]' /workspace/t.txt || true": "0",
            "rg '[[:digit:]]' /workspace/t.txt": "ab1",
            "cat /workspace/t.txt | grep '[[:digit:]]'": "ab1",
            "sed -n '/a[[:blank:]]b/p' /workspace/t.txt": "a b\n",
            "sed 's/[[:space:][:digit:]]/_/g' /workspace/t.txt | head -n 2": "a_b\nab_\n",
            "sed -E 's/([[:punct:]]+)x/<\\1>/' /workspace/t.txt | tail -n 2 | head -n 1": "<-]>\n",
            "awk '/[[:digit:]]/ {print $0}' /workspace/t.txt": "ab1",
            "awk '$1 ~ /^[[:upper:][:digit:]]/ {print $1}' /workspace/t.txt": "",
            "awk '{gsub(/[[:space:]]/, \"_\"); print}' /workspace/t.txt | head -n 1": "a_b\n",
        }.items():
            with self.subTest(command=command):
                self.assertEqual(self._out(command, self.FILES), expected)

    def test_text_that_only_looks_like_a_class_is_left_alone(self) -> None:
        self.assertEqual(self._out("grep -F '(a+)+' t", {"t": "(a+)+\n"}), "(a+)+")
        files = {"/workspace/t.txt": "x[[:space:]]y\n"}
        self.assertEqual(self._out("grep -F '[[:space:]]' /workspace/t.txt", files), "x[[:space:]]y")
        self.assertEqual(self._out(r"grep -o '\[\[:space' /workspace/t.txt", files), "[[:space")

    def test_a_class_that_does_not_exist_is_an_error_not_an_empty_result(self) -> None:
        commands = ["grep '[[:letters:]]' /workspace/t.txt", "grep '[:space:]' /workspace/t.txt",
                    "sed 's/[[:letters:]]//' /workspace/t.txt", "awk '/[[:letters:]]/ {print $1}' /workspace/t.txt"]
        results, _ = self._run_all(commands, self.FILES)
        for command, result in zip(commands, results, strict=True):
            with self.subTest(command=command):
                self.assertNotEqual(result["exit_code"], 0)
                self.assertRegex(result["stderr"], r"unknown character class \[:letters:\]|write \[\[:space:\]\]")

    def test_a_nested_repetition_is_still_refused(self) -> None:
        (result,), _ = self._run_all(["grep -E '([[:alpha:]]+)+$' /workspace/t.txt"], self.FILES)
        self.assertIn("nested inside another repetition", result["stderr"])


class ListingSizeTest(ShellCommandsTestBase):
    def test_ls_counts_bytes_like_wc(self) -> None:
        files = {"/workspace/t.txt": "中文 é\n"}
        self.assertIn("size=10 ", self._out("ls -l /workspace/t.txt", files))
        self.assertRegex(self._out("wc -c /workspace/t.txt", files), r"^\s*10\b")


class SearchOptionsTest(ShellCommandsTestBase):
    def test_one_file_is_searched_without_its_path(self) -> None:
        for command, expected in {
            "grep -n b /workspace/a.txt": "1:b\n3:b",
            "grep -n -A1 a /workspace/a.txt": "2:a\n3-b",
            "rg b /workspace/a.txt": "b\nb",
            "grep -H b /workspace/b.txt /workspace/a.txt": "/workspace/a.txt:1:b\n/workspace/a.txt:3:b",
            "grep -H c /workspace/a.txt": "/workspace/a.txt:4:c",
            "grep B1 /workspace/a.txt /workspace/b.txt": "/workspace/b.txt:1:B1",
            "grep ann /workspace/data.csv | cut -d, -f3": "30",
            "find /workspace/src -name app.py -exec grep -n TODO {} \\;": "3:# TODO fix",
        }.items():
            with self.subTest(command=command):
                self.assertEqual(self._out(command), expected)

    def test_byte_offsets(self) -> None:
        files = {"/workspace/t.txt": "中文 one\ntwo one one\n"}
        for command, expected in {
            "grep -b two /workspace/t.txt": "11:two one one",
            "grep -b -o one /workspace/t.txt": "7:one\n15:one\n19:one",
            "grep -nbo one /workspace/t.txt": "1:7:one\n2:15:one\n2:19:one",
            "grep -b -B1 two /workspace/t.txt": "0-中文 one\n11:two one one",
            "grep -H --byte-offset two /workspace/t.txt": "/workspace/t.txt:2:11:two one one",
            "cat /workspace/t.txt | grep -ob two": "11:two",
            "rg -bo two /workspace/t.txt": "11:two",
            "grep -b -o -F 'one one' /workspace/t.txt": "15:one one",
        }.items():
            with self.subTest(command=command):
                self.assertEqual(self._out(command, files), expected)

    def test_count_names_the_files_without_a_match(self) -> None:
        self.assertEqual(self._out("grep -c b /workspace/a.txt /workspace/b.txt"), "/workspace/a.txt:2\n/workspace/b.txt:0")
        self.assertEqual(self._out("rg -c b /workspace/a.txt /workspace/b.txt"), "/workspace/a.txt:2")
        self.assertEqual(
            self._out("find /workspace -name '?.txt' -exec grep -c b {} \\;"), "2\n0"
        )
        self.assertEqual(self._out("grep -c zzz /workspace/a.txt | cat"), "0\n")
        with self.assertLogs("iruka_vfs", level="ERROR"):
            (none, quiet), _ = self._run_all(["grep -c zzz /workspace/a.txt", "grep -qc zzz /workspace/a.txt"])
        self.assertEqual((none["exit_code"], none["stdout"]), (1, "0"))
        self.assertEqual((quiet["exit_code"], quiet["stdout"]), (1, ""))

    def test_find_without_a_match_is_not_a_failure(self) -> None:
        self.assertEqual(self._out("find /workspace -name '*.zip'"), "")
        self.assertEqual(self._out("find /workspace -name '*.zip' && echo done"), "done")

    def test_grep_options(self) -> None:
        self.assertEqual(self._out("grep -rn -w TODO /workspace"), "/workspace/src/app.py:3:# TODO fix")
        self.assertEqual(
            self._out("grep -ri todo /workspace --include='*.py'"),
            "/workspace/src/app.py:3:# TODO fix\n/workspace/src/util/helpers.py:1:def todo_list():",
        )
        self.assertEqual(self._out("grep -o 'T[A-Z]*' /workspace/src/app.py"), "TODO")
        self.assertEqual(self._out("grep -h -A1 import /workspace/src/app.py"), "import os\nx = 1")
        self.assertEqual(self._out("grep -E '^(a|c)$' /workspace/a.txt"), "a\nc")
        self.assertEqual(self._out("grep 'a\\|c' /workspace/a.txt"), "a\nc")
        self.assertEqual(self._out("grep -F 'x = 1' /workspace/src"), "/workspace/src/app.py:2:x = 1")
        self.assertEqual(self._out("grep -L -i todo /workspace/a.txt /workspace/src"), "/workspace/a.txt")
        self.assertEqual(self._out("grep -q b /workspace/a.txt"), "")
        self.assertEqual(self._out("grep -e a -e c /workspace/a.txt"), "a\nc")
        self.assertEqual(self._out("grep -m1 b /workspace/a.txt"), "b")
        self.assertEqual(self._out("grep -x -c b /workspace/a.txt"), "2")

    def test_grep_on_piped_input_numbers_the_real_lines(self) -> None:
        self.assertEqual(self._out("cat /workspace/a.txt | grep -n b"), "1:b\n3:b")
        self.assertEqual(self._out("cat /workspace/a.txt | grep -v b | grep -c ''"), "2")
        self.assertEqual(self._out("grep -c b < /workspace/a.txt"), "2")

    def test_rg_options(self) -> None:
        self.assertEqual(
            self._out("rg --files /workspace/src"),
            "/workspace/src/app.py\n/workspace/src/notes.md\n/workspace/src/util/helpers.py",
        )
        self.assertEqual(self._out("rg -n import -g '*.py' /workspace"), "/workspace/src/app.py:1:import os")
        self.assertEqual(self._out("cd /workspace/src && rg -t md todo"), "/workspace/src/notes.md:2:todo later")
        self.assertEqual(self._out("rg -i -l todo /workspace -g '!*.md'"), "/workspace/src/app.py\n/workspace/src/util/helpers.py")
        self.assertEqual(self._out("rg -C1 'x = 1' /workspace/src/app.py"), "import os\nx = 1\n# TODO fix")

    def test_find_predicates_and_delete(self) -> None:
        self.assertEqual(self._out("find /workspace -iname '*.PY'"), "/workspace/src/app.py\n/workspace/src/util/helpers.py")
        self.assertEqual(self._out("find /workspace/src -type f -not -name '*.py'"), "/workspace/src/notes.md")
        self.assertEqual(self._out("find /workspace/src -mindepth 2 -type f"), "/workspace/src/util/helpers.py")
        self.assertEqual(self._out("find /workspace -path '*/deep/*'"), "/workspace/tmp/deep/two.tmp")
        self.assertEqual(
            self._out("find /workspace/src -name '*.py' -exec wc -l {} +"),
            "3 /workspace/src/app.py\n2 /workspace/src/util/helpers.py\n5 total",
        )
        results, tree = self._run_all(["find /workspace -name '*.tmp' -delete", "find /workspace/tmp -type d -empty"])
        self.assertEqual(results[0]["stdout"], "removed /workspace/tmp/deep/two.tmp\nremoved /workspace/tmp/one.tmp")
        self.assertEqual(results[0]["artifacts"]["removed_paths"], ["/workspace/tmp/deep/two.tmp", "/workspace/tmp/one.tmp"])
        self.assertEqual(results[1]["stdout"], "/workspace/tmp/deep")
        self.assertEqual(sorted(tree), sorted(path for path in FILES if not path.endswith(".tmp")))


class ShellSyntaxTest(ShellCommandsTestBase):
    def test_lines_run_in_turn_and_stop_at_nothing(self) -> None:
        results, tree = self._run_all(
            [
                "pwd\nls /workspace/tmp",
                "mkdir -p /workspace/out\ncat <<'EOF' > /workspace/out/a.md\nuse `x` and $(y) and $z\nEOF\n"
                "cat <<EOF > /workspace/out/b.md\nsecond\nEOF\nwc -l /workspace/out/a.md /workspace/out/b.md",
                "echo -e 'x\\ty\\nz' > /workspace/out/c.txt; echo -n tail >> /workspace/out/c.txt",
                "ls /workspace/nope 2>&1 | wc -l",
                "true && echo ok ; false || true",
            ]
        )
        self.assertEqual(results[0]["stdout"], "/workspace\ndeep/\none.tmp")
        self.assertEqual(results[1]["stdout"].splitlines()[-3:], ["1 /workspace/out/a.md", "1 /workspace/out/b.md", "2 total"])
        self.assertEqual(tree["/workspace/out/a.md"], "use `x` and $(y) and $z\n")
        self.assertEqual(tree["/workspace/out/c.txt"], "x\ty\nz\ntail")
        self.assertEqual(results[3]["stdout"], "1")
        self.assertEqual((results[4]["exit_code"], results[4]["stdout"]), (0, "ok"))

    def test_a_variable_is_refused_before_anything_runs(self) -> None:
        with self.assertLogs("iruka_vfs", level="ERROR"):
            results, tree = self._run_all(["rm -rf $TARGET/tmp", "for f in /workspace/*.txt; do rm $f; done"])
        self.assertEqual(results[0]["exit_code"], 2)
        self.assertEqual(results[0]["artifacts"]["parse_error"]["kind"], "unsupported_variable")
        self.assertNotEqual(results[1]["exit_code"], 0)
        self.assertEqual(tree, FILES)

    def test_control_flow_is_refused_as_a_whole(self) -> None:
        with self.assertLogs("iruka_vfs", level="ERROR"):
            results, tree = self._run_all(
                [
                    "rm /workspace/b.txt; for f in a b; do rm /workspace/a.txt; done",
                    "if grep -q b /workspace/a.txt; then rm /workspace/a.txt; fi",
                ]
            )
        for result in results:
            self.assertEqual(result["exit_code"], 2)
            self.assertEqual(result["artifacts"]["parse_error"]["kind"], "unsupported_control_flow")
            self.assertIn("nothing was run", result["stderr"])
        self.assertEqual(tree, FILES)

    def test_xargs_head_tail_and_echo_fallback(self) -> None:
        with self.assertLogs("iruka_vfs", level="ERROR"):
            results, tree = self._run_all(
                [
                    "tail -n +3 /workspace/a.txt",
                    "head -n -1 /workspace/a.txt",
                    "find /workspace/tmp -name '*.tmp' | xargs -I {} mv {} /workspace/src",
                    "ls /workspace/*.txt | xargs -n 1 basename",
                    "cat /workspace/missing.txt || echo 'not there'",
                    "cat /workspace/b.txt || echo 'not there'",
                    "find /workspace -name '*.csv' | xargs -I{} cp {} /workspace/missing/dir/",
                ]
            )
        self.assertEqual(results[0]["stdout"], "b\nc\n")
        self.assertEqual(results[1]["stdout"], "b\na\nb\n")
        self.assertIn("/workspace/src/one.tmp", tree)
        self.assertIn("/workspace/src/two.tmp", tree)
        self.assertEqual(results[3]["stdout"], "a.txt\nb.txt\nbare.txt")
        self.assertEqual((results[4]["exit_code"], results[4]["stdout"].splitlines()[-1]), (0, "not there"))
        self.assertEqual(results[5]["stdout"], "B1\n")
        self.assertEqual(results[6]["exit_code"], 1)
        self.assertIn("stopped after 0 of 1 inputs", results[6]["stderr"])

    def test_find_prints_paths_the_way_the_start_was_written(self) -> None:
        results, tree = self._run_all(
            [
                "find src -type f",
                "cd /workspace/src && find . -name '*.py'",
                "cd /workspace/src && find -name '*.py'",
                "cd /workspace && find src -type f | sed 's#^src/##'",
                "find /workspace/src -name '*.md'",
                "cd /workspace && find src/ -name app.py",
                "cd /workspace && find src -path 'src/util/*'",
                "find . -maxdepth 0",
                "cd /workspace && find src -name '*.py' | xargs grep -l TODO",
                "cd /workspace && find src -name notes.md -exec cat {} \\;",
                "cd /workspace/tmp && find . -name '*.tmp' -delete && find . -type f",
            ]
        )
        self.assertEqual([result["exit_code"] for result in results[:-1]], [0] * 10)
        out = [result["stdout"] for result in results]
        self.assertEqual(sorted(out[0].splitlines()), ["src/app.py", "src/notes.md", "src/util/helpers.py"])
        self.assertEqual(out[1], "./app.py\n./util/helpers.py")
        self.assertEqual(out[2], out[1])
        self.assertEqual(sorted(out[3].splitlines()), ["app.py", "notes.md", "util/helpers.py"])
        self.assertEqual(out[4], "/workspace/src/notes.md")
        self.assertEqual(out[5], "src/app.py")
        self.assertEqual(out[6], "src/util/helpers.py")
        self.assertEqual(out[7], ".")
        self.assertEqual(out[8], "/workspace/src/app.py")
        self.assertEqual(out[9], "# Notes\ntodo later")
        self.assertEqual(results[10]["artifacts"]["removed_paths"], ["/workspace/tmp/deep/two.tmp", "/workspace/tmp/one.tmp"])
        self.assertNotIn("/workspace/tmp/one.tmp", tree)
        self.assertIn("/workspace/a.txt", tree)

    def test_find_exec_replaces_the_placeholder_inside_an_argument(self) -> None:
        results, tree = self._run_all(
            [
                "find /workspace/tmp -type f -name '*.tmp' -exec mv {} {}.old \\;",
                "find /workspace/tmp -type f -print0 | xargs -0 wc -l",
                "cat /workspace/a.txt > /dev/null && echo quiet",
                "find /workspace/tmp -type f | xargs basename",
                "echo aXb | sed 's#X#/#  # swap'",
            ]
        )
        self.assertEqual([result["exit_code"] for result in results], [0] * 5, [result["stderr"] for result in results])
        self.assertEqual(sorted(path for path in tree if "/tmp/" in path), ["/workspace/tmp/deep/two.tmp.old", "/workspace/tmp/one.tmp.old"])
        self.assertEqual(results[1]["stdout"].splitlines()[-1], "2 total")
        self.assertEqual(results[2]["stdout"], "quiet")
        self.assertEqual(results[3]["stdout"], "two.tmp.old\none.tmp.old")
        self.assertEqual(results[4]["stdout"], "a/b\n")

    def test_reading_from_a_file_that_is_missing(self) -> None:
        with self.assertLogs("iruka_vfs", level="ERROR"):
            (result,), _ = self._run_all(["wc -l < /workspace/missing.txt"])
        self.assertEqual(result["exit_code"], 1)
        self.assertIn("missing.txt", result["stderr"])

    def test_or_runs_the_next_command_only_after_a_failure(self) -> None:
        with self.assertLogs("iruka_vfs", level="ERROR"):
            results, _ = self._run_all(
                [
                    "cat /workspace/missing.txt 2>/dev/null || cat /workspace/bare.txt",
                    "cat /workspace/bare.txt || cat /workspace/a.txt",
                    "cat /workspace/missing.txt 2>/dev/null || cat /workspace/nope.txt 2>/dev/null || echo last",
                    "false && echo skipped || echo recovered",
                    "true || echo skipped && echo after",
                    "cat /workspace/missing.txt || true",
                    "cat /workspace/missing.txt 2>/dev/null || cat /workspace/nope.txt",
                ]
            )
        self.assertEqual([r["stdout"] for r in results[:5]], ["no newline", "no newline", "last", "recovered", "after"])
        self.assertEqual([r["exit_code"] for r in results], [0, 0, 0, 0, 0, 0, 1])
        self.assertTrue(results[5]["artifacts"]["ignored_error"])
        self.assertIn("nope.txt", results[6]["stderr"])

    def test_groups_run_their_commands_as_one_step(self) -> None:
        with self.assertLogs("iruka_vfs", level="ERROR"):
            results, tree = self._run_all(
                [
                    "(echo one; echo two)",
                    "cd /workspace && (echo head; cat b.txt) > /workspace/grouped.txt && cat /workspace/grouped.txt",
                    "{ echo b; echo a; } | sort",
                    "(cd /workspace/sub && ls) && ls /workspace/sub > /dev/null && cat b.txt",
                    "false || (echo x && echo y)",
                    "(cat /workspace/missing.txt || echo fallback) 2>/dev/null",
                    "find /workspace -name b.txt -exec cat {} \\;",
                    "(echo a; for f in x; do echo $f; done)",
                    "(echo a) extra",
                    "diff <(sort /workspace/a.txt) /workspace/a.txt",
                ],
                {**FILES, "/workspace/sub/inner.txt": "i\n"},
            )
        self.assertEqual(results[0]["stdout"], "one\ntwo")
        self.assertEqual(tree["/workspace/grouped.txt"], "head\nB1\n")
        self.assertEqual(results[2]["stdout"], "a\nb")
        self.assertEqual(results[3]["stdout"], "inner.txt\nB1\n")  # the cd did not outlive the group
        self.assertEqual(results[4]["stdout"], "x\ny")
        self.assertEqual((results[5]["stdout"], results[5]["stderr"]), ("fallback", ""))
        self.assertEqual(results[6]["stdout"], "B1")
        self.assertEqual((results[7]["exit_code"], results[7]["stdout"]), (2, ""))
        self.assertIn("control flow", results[7]["stderr"])
        self.assertEqual(results[8]["artifacts"]["parse_error"]["kind"], "unsupported_after_group")
        self.assertEqual(results[9]["artifacts"]["parse_error"]["kind"], "unsupported_process_substitution")

    def test_find_type_l_and_printf(self) -> None:
        results, _ = self._run_all(
            [
                "cd /workspace && find sub -type f -o -type l",
                "find /workspace/sub -type l",
                "cd /workspace && find sub -type f -printf '%f in %h (%P)\\n'",
                "find /workspace/sub -printf '%s\\n'",
            ],
            {**FILES, "/workspace/sub/inner.txt": "i\n"},
        )
        self.assertEqual(results[0]["stdout"], "sub/inner.txt")
        self.assertEqual(results[1]["stdout"], "")
        self.assertEqual(results[2]["stdout"], "inner.txt in sub (inner.txt)")
        self.assertIn("unsupported -printf directive %s", results[3]["stderr"])

    def test_awk_substitution_and_counting_forms(self) -> None:
        log = {"/workspace/access.log": "a GET 200 5\nb GET 404 7\nc POST 200 1\n"}
        commands = [
            """awk '{c[$3]++} END {for (s in c) print s, c[s]}' /workspace/access.log""",
            """awk '{s[$3] += $4} END {for (k in s) {print k ": " s[k]}}' /workspace/access.log""",
            """awk '{total += $4} END {print total}' /workspace/access.log""",
            """awk '$3 == 200 {n++} END {print n}' /workspace/access.log""",
            """awk '{gsub(/GET/, "FETCH"); print}' /workspace/access.log""",
            """awk '/POST/ {sub(/[0-9]+/, "(&)"); print $0}' /workspace/access.log""",
            """awk '{gsub(/ /, "\\t")}1' /workspace/access.log""",
        ]
        results, _ = self._run_all(commands, log)
        self.assertEqual(
            [r["stdout"] for r in results],
            ["200 2\n404 1", "200: 6\n404: 7", "13", "2", "a FETCH 200 5\nb FETCH 404 7\nc POST 200 1", "c POST (200) 1",
             "a\tGET\t200\t5\nb\tGET\t404\t7\nc\tPOST\t200\t1"],
        )

    def test_an_interpreter_is_refused_with_what_to_use_instead(self) -> None:
        with self.assertLogs("iruka_vfs", level="ERROR"):
            (result,), _ = self._run_all(["python3 - <<'PY'\nprint(1)\nPY"])
        self.assertEqual(result["exit_code"], 127)
        self.assertIn("unsupported command: python3. No script interpreter runs here", result["stderr"])
        self.assertIn("sed -i", result["stderr"])

    def test_a_pipe_goes_on_after_a_command_that_only_reports_a_status(self) -> None:
        with self.assertLogs("iruka_vfs", level="ERROR"):
            results, _ = self._run_all(
                [
                    "diff /workspace/a.txt /workspace/b.txt | grep -E '^[<>]' | cut -c 3- | sort -u",
                    "grep zzz /workspace/a.txt | wc -l",
                    "grep zzz /workspace/a.txt | grep yyy",
                    "cat /workspace/missing.txt | wc -l",
                    "false | echo ran",
                ]
            )
        self.assertEqual((results[0]["exit_code"], results[0]["stdout"]), (0, "B1\na\nb\nc"))
        self.assertEqual((results[1]["exit_code"], results[1]["stdout"]), (0, "0"))
        self.assertEqual((results[2]["exit_code"], results[2]["stdout"], results[2]["stderr"]), (1, "", ""))
        self.assertEqual(results[3]["exit_code"], 1)  # a real error still stops the pipe and is shown
        self.assertIn("missing.txt", results[3]["stderr"])
        self.assertEqual((results[4]["exit_code"], results[4]["stdout"]), (0, "ran"))

    def test_a_quoted_operator_does_not_redirect_or_pipe(self) -> None:
        results, tree = self._run_all(
            [
                "cd /workspace && echo '>' marker.txt",
                "echo 'a|b' > /workspace/table.md && grep -c '|' /workspace/table.md",
                "echo 'x 2>/dev/null y; z && w'",
                "(\n echo two\n echo one\n) | sort",
            ]
        )
        self.assertEqual([r["stdout"] for r in results], ["> marker.txt", "1", "x 2>/dev/null y; z && w", "one\ntwo"])
        self.assertNotIn("/workspace/marker.txt", tree)

    def test_test_command_answers_with_its_exit_code(self) -> None:
        with self.assertLogs("iruka_vfs", level="ERROR"):
            results, tree = self._run_all(
                [
                    "test -f /workspace/a.txt && echo file",
                    "[ -d /workspace/src ] && echo dir",
                    "test -f /workspace/src || echo not-a-file",
                    "[ ! -e /workspace/nope.txt ] && echo absent",
                    "cd /workspace && (test -f nope.log && echo yes || echo no)",
                    "test -s /workspace/a.txt && test -n text && [ a = a ] && [ a != b ] && echo all",
                    "test -f /workspace/nope.txt",
                    "[ -f /workspace/a.txt",
                    "test -x /workspace/a.txt",
                ]
            )
        self.assertEqual([r["stdout"] for r in results[:6]], ["file", "dir", "not-a-file", "absent", "no", "all"])
        self.assertEqual([(r["exit_code"], r["stdout"]) for r in results[6:]], [(1, ""), (2, ""), (2, "")])
        self.assertEqual(results[6]["stderr"], "")
        self.assertIn("Supported: test", results[8]["stderr"])

    def test_mv_takes_the_target_first_with_t_and_names_a_conflict(self) -> None:
        with self.assertLogs("iruka_vfs", level="ERROR"):
            results, tree = self._run_all(
                [
                    "mkdir /workspace/dest && mv -t /workspace/dest /workspace/a.txt /workspace/b.txt",
                    "cp -t /workspace/dest /workspace/bare.txt",
                    "mv /workspace/bare.txt /workspace/bare.txt",
                    "mv /workspace/bare.txt /workspace/data.csv",
                ]
            )
        self.assertEqual(results[0]["exit_code"], 0)
        self.assertEqual(tree["/workspace/dest/a.txt"], "b\na\nb\nc\n")
        self.assertEqual(tree["/workspace/dest/bare.txt"], "no newline")
        self.assertNotIn("/workspace/a.txt", tree)
        self.assertEqual((results[2]["exit_code"], results[2]["stderr"]), (1, "mv: '/workspace/bare.txt' and '/workspace/bare.txt' are the same file"))
        self.assertEqual((results[3]["exit_code"], results[3]["stderr"]), (0, ""))
        self.assertEqual(tree["/workspace/data.csv"], "no newline")
        self.assertNotIn("/workspace/bare.txt", tree)

    def test_mv_replaces_an_existing_file_and_n_keeps_it(self) -> None:
        with self.assertLogs("iruka_vfs", level="ERROR"):
            results, tree = self._run_all(
                [
                    "sed 's/a/A/' /workspace/a.txt > /workspace/a.tmp && mv /workspace/a.tmp /workspace/a.txt",
                    "mv -n /workspace/b.txt /workspace/a.txt",
                    "mkdir /workspace/d && mv /workspace/d /workspace/a.txt",
                    "mkdir /workspace/e && echo new > /workspace/e/b.txt && mv /workspace/e/b.txt /workspace",
                ]
            )
        self.assertEqual([r["exit_code"] for r in results], [0, 0, 1, 0])
        self.assertEqual(tree["/workspace/a.txt"], "b\nA\nb\nc\n")
        self.assertNotIn("/workspace/a.tmp", tree)
        self.assertIn("not moved", results[1]["stdout"])
        self.assertIn("cannot overwrite the file /workspace/a.txt with the directory", results[2]["stderr"])
        self.assertEqual(tree["/workspace/b.txt"], "new\n")
        self.assertNotIn("/workspace/e/b.txt", tree)

    def test_an_option_value_may_start_with_two_dashes(self) -> None:
        files = {"/workspace/app.cfg": "name=billing\nreplicas=2\nmode=--quiet\n"}
        diff = "--- a/app.cfg\n+++ b/app.cfg\n@@ -1,3 +1,3 @@\n name=billing\n-replicas=2\n+replicas=4\n mode=--quiet\n"
        results, tree = self._run_all(
            [
                f"patch --path /workspace/app.cfg --unified '{diff}'",
                "edit /workspace/app.cfg --find '--quiet' --replace '--verbose'",
                "edit /workspace/app.cfg --find name=billing --replace name=pay --all",
            ],
            files,
        )
        self.assertEqual([(r["exit_code"], r["stderr"]) for r in results], [(0, "")] * 3)
        self.assertEqual(tree["/workspace/app.cfg"], "name=pay\nreplicas=4\nmode=--verbose\n")


class TextToolsTest(unittest.TestCase):
    def test_sort_and_uniq(self) -> None:
        self.assertEqual(text_tools.sort_lines(["10", "9", "x", "2"], numeric=True), ["x", "2", "9", "10"])
        self.assertEqual(text_tools.sort_lines(["b 2", "a 10", "c 1"], numeric=True, key_field=2, reverse=True), ["a 10", "b 2", "c 1"])
        self.assertEqual(text_tools.sort_lines(["B", "a", "b"], unique=True, ignore_case=True), ["a", "B"])
        self.assertEqual(text_tools.uniq_lines(["a", "a", "b", "a"]), ["a", "b", "a"])
        self.assertEqual(text_tools.uniq_lines(["a", "a", "b"], repeated=True), ["a"])
        self.assertEqual(text_tools.uniq_lines(["a", "a", "b"], unique=True), ["b"])

    def test_cut_and_tr(self) -> None:
        self.assertEqual(text_tools.cut_lines(["a:b:c", "plain"], delimiter=":", fields="1,3-"), ["a:c", "plain"])
        self.assertEqual(text_tools.cut_lines(["a:b:c", "plain"], delimiter=":", fields="2", only_delimited=True), ["b"])
        self.assertEqual(text_tools.tr_text("Hello  World", "[:upper:]", "[:lower:]"), "hello  world")
        self.assertEqual(text_tools.tr_text("a  b", " ", squeeze=True), "a b")
        self.assertEqual(text_tools.tr_text("a-b_c", "-_", delete=True), "abc")
        with self.assertRaises(text_tools.ToolUsageError):
            text_tools.cut_lines(["a"], delimiter=",", fields="x")

    def test_sed_addresses_and_commands(self) -> None:
        def sed(script: str, text: str = "one\ntwo\nthree\n", **options) -> str:
            return text_tools.apply_sed(text, text_tools.parse_sed([script], extended=options.pop("extended", False)), **options)

        self.assertEqual(sed("2,3s/t/T/"), "one\nTwo\nThree\n")
        self.assertEqual(sed("/two/,$d"), "one\n")
        self.assertEqual(sed("2!d"), "two\n")
        self.assertEqual(sed("$a four"), "one\ntwo\nthree\nfour\n")
        self.assertEqual(sed("1i zero"), "zero\none\ntwo\nthree\n")
        self.assertEqual(sed("2c TWO"), "one\nTWO\nthree\n")
        self.assertEqual(sed("s/o/0/2", "foo boo\n"), "fo0 boo\n")
        self.assertEqual(sed("s/\\(o\\)ne/[\\1]/"), "[o]\ntwo\nthree\n")
        self.assertEqual(sed("s/(t)(w)/\\2\\1/", extended=True), "one\nwto\nthree\n")
        self.assertEqual(sed("s/e$/&!/"), "one!\ntwo\nthree!\n")
        self.assertEqual(sed("s/two/a\\/b/"), "one\na/b\nthree\n")
        self.assertEqual(sed("2q"), "one\ntwo\n")
        self.assertEqual(sed("s/t/T/p", quiet=True), "Two\nThree\n")
        self.assertEqual(sed("s/x/y/", "no newline"), "no newline")
        with self.assertRaises(text_tools.ToolUsageError):
            text_tools.parse_sed(["y/abc/xyz/"])

    def test_diff_and_counts(self) -> None:
        self.assertEqual(text_tools.unified_diff("a\n", "a\n", before_name="x", after_name="y"), "")
        self.assertEqual(text_tools.normal_diff("a\nb\nc\n", "a\nc\nd\ne\n"), "2d1\n< b\n3a3,4\n> d\n> e")
        self.assertEqual(text_tools.normal_diff("a\nb\n", "a\nB\n"), "2c2\n< b\n---\n> B")
        self.assertEqual(text_tools.count_text("a b\nc\n"), {"lines": 2, "words": 3, "bytes": 6, "chars": 6})
        self.assertEqual(text_tools.count_text("é")["bytes"], 2)
