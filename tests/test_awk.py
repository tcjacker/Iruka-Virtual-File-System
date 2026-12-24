"""awk: what programs compute, what is refused, and that none can run away."""
from __future__ import annotations

import unittest
from unittest.mock import patch

from iruka_vfs import constants
from iruka_vfs.limits import WorkspaceLimitError, search_time_budget
from iruka_vfs.runtime.awk import run_awk
from iruka_vfs.runtime.text_tools import ToolUsageError
from tests.test_shell_commands import ShellCommandsTestBase

TABLE = "id,name,amt\n1,ann,30\n2,bob,7\n3,cy,30.5\n"


def awk(program: str, text: str = TABLE, separator: str | None = ",", **variables: str) -> str:
    return run_awk(program, [("t.csv", text)], separator=separator, variables=variables).text


class ProgramTest(unittest.TestCase):
    def check(self, cases: dict[str, str], **options) -> None:
        for program, expected in cases.items():
            with self.subTest(program=program):
                self.assertEqual(awk(program, **options), expected)

    def test_programs_models_wrote_that_used_to_be_refused(self) -> None:
        self.check({
            'NR>1 {s += $3} END {print "sum:", s}': "sum: 67.5\n",
            '$3>=30 {print $1 "," "A"} $3<30 {print $1 "," "notA"}': "id,A\n1,A\n2,notA\n3,A\n",
            "NR==1 {for(i=1;i<=NF;i++) print i \":\" $i}": "1:id\n2:name\n3:amt\n",
            'NR>1 { if ($3<m || m=="") m=$3 } END {printf "cheapest=%s\\n", m}': "cheapest=7\n",
            "BEGIN { a=250.00+180.00; b=45000+2500; printf \"a=%.2f total=%.2f\\n\", a, a+b }": "a=430.00 total=47930.00\n",
            "FNR==2 { split(FILENAME, a, \".\"); print a[1] \",\" $2 }": "t,ann\n",
            '{n[$2]++} END {for (k in n) if (n[k] >= 1) print n[k], k}': "1 name\n1 ann\n1 bob\n1 cy\n",
        })
        self.check({'{if (NF>1) print tolower($NF); else print "(no-ext)"}': "txt\n(no-ext)\n"}, text="a.TXT\nREADME\n", separator=".")
        self.check({'{n=split($0,a,"/"); print n-3, substr($0, length("/w/")+1)}': "1 x/y\n"}, text="/w/x/y\n", separator=None)
        self.check({'{print index($0, "world"), length($0), substr($0, 7, 3)}': "7 15 wor\n"}, text="hello world foo\n", separator=None)
        self.check(
            {'{ for(i=1;i<=length($0);i++){ c=substr($0,i,1); if(c==" ") print i } }': "2\n4\n"}, text="a b c\n", separator=None
        )

    def test_values_are_numbers_or_text_as_in_awk(self) -> None:
        self.check({
            "NR>1 && $3 > 8 {print $2}": "ann\ncy\n",
            'BEGIN {if ("10" < "9") print "text"; if (10 > 9) print "number"}': "text\nnumber\n",
            'BEGIN {if (x == 0 && x == "") print "unset"}': "unset\n",
            "BEGIN {print 0.1+0.2, 1/3, 95624.46, 2^10, -2^2, 7%3, int(-3.7)}": "0.3 0.333333 95624.5 1024 -4 1 -3\n",
            'BEGIN {print 1 " " 2, 1 -1, "a" 1+2 "b"}': "1 2 0 a3b\n",
        })

    def test_fields_and_separators(self) -> None:
        self.check({
            'BEGIN {OFS=";"} NR==2 {$1=$1; print}': "1;ann;30\n",
            'BEGIN {OFS="-"} NR==2 {$5="z"; print NF, $0}': "5-1-ann-30--z\n",
            "NR==2 {NF=2; print}": "1 ann\n",
            "NR==2 {print $NF, $(NF-1), $NF-1}": "30 ann 29\n",
        })
        self.assertEqual(awk("NR==n {print $2}", n="3"), "bob\n")
        self.assertEqual(awk("{print NF}", "a b\n\n", None), "2\n0\n")

    def test_substitution_control_flow_and_ranges(self) -> None:
        self.check({
            'NR==2 {gsub("n", "[&]", $2); print $2; print}': "a[n][n]\n1 a[n][n] 30\n",
            r'NR==2 {sub(/n/, "\\&"); print}': "1,a&n,30\n",
            "/ann/,/bob/": "1,ann,30\n2,bob,7\n",
            "BEGIN {while (i < 5) {i++; if (i == 2) continue; if (i == 4) break; print i}}": "1\n3\n",
            "BEGIN {do {j++} while (j < 5); print j}": "5\n",
            "match($2, /n+/) {print RSTART, RLENGTH}": "1 1\n2 2\n",
            '!seen[length($2)]++ {print $2} END {delete seen[2]; print length(seen)}': "name\nann\ncy\n2\n",
        })

    def test_exit_gives_the_exit_code_and_still_runs_end(self) -> None:
        result = run_awk('NR==2 {exit 3} {print} END {print "end"}', [("t", TABLE)])
        self.assertEqual((result.text, result.exit_code), ("id,name,amt\nend\n", 3))

    def test_what_reaches_outside_the_program_is_refused_by_name(self) -> None:
        for program, message in {
            '{print $1 > "x"}': "output to a file or command",
            '{print $1 | "sort"}': "output to a file or command",
            '{system("ls")}': "system()",
            "{getline x; print x}": "getline",
            "function f(x) {return x} {print f($1)}": "own functions",
            'BEGIN {RS=""} {print}': "RS",
            "{foo($1)}": "unknown function foo()",
            "{print $1": "missing }",
            "/[/ {print}": "regular expression|regex",
            "BEGIN {print 1/0}": "division by zero",
            "{a[1]=1; print a}": "a is an array",
        }.items():
            with self.subTest(program=program), self.assertRaisesRegex(ToolUsageError, message.replace("()", r"\(\)")):
                awk(program)

    def test_no_program_can_run_on_or_grow_without_end(self) -> None:
        with patch.object(constants, "VFS_SEARCH_TIME_BUDGET_SECONDS", 0.05):
            for program in ("BEGIN {while (1) x++}", "BEGIN {for (;;) ;}", "BEGIN {do ; while (1)}"):
                with self.subTest(program=program), search_time_budget(), self.assertRaises(WorkspaceLimitError):
                    awk(program)
        with patch.object(constants, "VFS_MAX_FILE_BYTES", 10_000):
            for program in ('BEGIN {s="x"; while (1) s = s s}', 'BEGIN {while (1) print "line"}', 'BEGIN {s="aaaa"; while (1) gsub(/a/, "aa", s)}'):
                with self.subTest(program=program), search_time_budget(), self.assertRaises(WorkspaceLimitError):
                    awk(program)
        for program in ('BEGIN {printf "%999999999d", 1}', "BEGIN {$999999999 = 1}", "BEGIN {print " + "(" * 5000 + "1" + ")" * 5000 + "}"):
            with self.subTest(program=program[:40]), self.assertRaises(ToolUsageError):
                awk(program)
        with self.assertRaises(WorkspaceLimitError):
            awk("/(a+)+$/")


class AwkCommandTest(ShellCommandsTestBase):
    def test_files_options_and_output(self) -> None:
        for command, expected in {
            "awk 'FNR==1 {print FILENAME, NR}' /workspace/a.txt /workspace/b.txt": "/workspace/a.txt 1\n/workspace/b.txt 5",
            "awk -F, -v min=30 -v label=x '$3 >= min && NR > 1 {print label, $2}' /workspace/data.csv": "x ann\nx cy",
            "echo 'a b' | awk '{print $2}'": "b",
            "awk 'BEGIN {printf \"%s-\", \"a\"}'": "a-",
            "awk 'BEGIN {printf \"a\\n\"}' | wc -l": "1",
        }.items():
            with self.subTest(command=command):
                self.assertEqual(self._out(command).strip(), expected)

    def test_printf_without_a_newline_reaches_a_file_as_it_is(self) -> None:
        _, tree = self._run_all(["awk 'BEGIN {printf \"a\"}' > /workspace/x", "awk 'BEGIN {print \"a\"}' > /workspace/y"])
        self.assertEqual((tree["/workspace/x"], tree["/workspace/y"]), ("a", "a\n"))

    def test_a_program_that_runs_on_fails_and_the_workspace_goes_on(self) -> None:
        with patch.object(constants, "VFS_SEARCH_TIME_BUDGET_SECONDS", 0.05), self.assertLogs("iruka_vfs", level="ERROR"):
            results, _ = self._run_all(["awk 'BEGIN {while (1) x++}'", "echo ok"])
        self.assertEqual((results[0]["exit_code"], results[1]["stdout"]), (1, "ok"))


if __name__ == "__main__":
    unittest.main()
