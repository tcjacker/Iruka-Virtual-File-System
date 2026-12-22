from __future__ import annotations

import unittest

from iruka_vfs.command_parser import parse_pipeline_and_redirect, split_chain


class CommandParserTest(unittest.TestCase):
    def test_split_chain_preserves_and_operator(self) -> None:
        pieces = split_chain("echo hi && cat file.txt")
        self.assertEqual(
            pieces,
            [
                {"op": ";", "cmd": "echo hi"},
                {"op": "&&", "cmd": "cat file.txt"},
            ],
        )

    def test_parse_pipeline_and_redirect(self) -> None:
        parsed, error = parse_pipeline_and_redirect("cat a.txt | rg hello > out.txt")
        self.assertIsNone(error)
        self.assertEqual(parsed["pipeline"], [["cat", "a.txt"], ["rg", "hello"]])
        self.assertEqual(parsed["redirect"], {"op": ">", "path": "out.txt", "force": False})

    def test_parse_heredoc_redirect(self) -> None:
        parsed, error = parse_pipeline_and_redirect("cat <<'EOF' > out.txt\nhello\nworld\nEOF")
        self.assertIsNone(error)
        self.assertEqual(parsed["pipeline"], [["cat"]])
        self.assertEqual(parsed["redirect"], {"op": ">", "path": "out.txt", "force": False})
        self.assertEqual(parsed["stdin_text"], "hello\nworld\n")

    def test_split_chain_preserves_heredoc_body(self) -> None:
        pieces = split_chain("mkdir -p /workspace/characters && cat <<'EOF' > /workspace/characters/ch1.md\n# 第一章\nEOF")
        self.assertEqual(
            pieces,
            [
                {"op": ";", "cmd": "mkdir -p /workspace/characters"},
                {"op": "&&", "cmd": "cat <<'EOF' > /workspace/characters/ch1.md\n# 第一章\nEOF"},
            ],
        )

    def test_rejects_or_operator_with_explicit_error(self) -> None:
        parsed, error = parse_pipeline_and_redirect("cat a.txt || cat b.txt")
        self.assertEqual(parsed, {})
        self.assertEqual(
            error,
            "parse error: unsupported `|| cat b.txt` fallback. "
            "Supported forms are `|| true`, `|| :`, `|| help`, and `|| echo <text>`. "
            "Otherwise remove the `|| ...` tail and run the main command directly, or rewrite it as `;` / `&&` explicitly.",
        )

    def test_input_redirect_names_the_file_the_first_command_reads(self) -> None:
        parsed, error = parse_pipeline_and_redirect("tr a-z A-Z < input.txt | sort > out.txt")
        self.assertIsNone(error)
        self.assertEqual(parsed["pipeline"], [["tr", "a-z", "A-Z"], ["sort"]])
        self.assertEqual((parsed["stdin_path"], parsed["redirect"]["path"]), ("input.txt", "out.txt"))
        parsed, error = parse_pipeline_and_redirect("grep '<div>' page.html")
        self.assertEqual((parsed["pipeline"], parsed["stdin_path"]), ([["grep", "<div>", "page.html"]], None))
        parsed, error = parse_pipeline_and_redirect("cat a.txt | sort < b.txt")
        self.assertEqual(parsed, {})
        self.assertIn("only supported once, on the first command of a pipe", error)

    def test_unquoted_globs_are_marked_and_quoted_ones_are_not(self) -> None:
        from iruka_vfs.command_parser import GlobToken

        parsed, error = parse_pipeline_and_redirect("ls *.txt 'a*b' \"c?\" d\\*e notes/")
        self.assertIsNone(error)
        argv = parsed["pipeline"][0]
        self.assertEqual(argv, ["ls", "*.txt", "a*b", "c?", "d*e", "notes/"])
        self.assertEqual([isinstance(token, GlobToken) for token in argv], [False, True, False, False, False, False])

    def test_lines_are_commands_and_a_heredoc_may_be_followed_by_more(self) -> None:
        self.assertEqual(split_chain("pwd\nls /workspace"), [{"op": ";", "cmd": "pwd"}, {"op": ";", "cmd": "ls /workspace"}])
        self.assertEqual(split_chain("echo 'two\nlines' > f"), [{"op": ";", "cmd": "echo 'two\nlines' > f"}])
        self.assertEqual(split_chain("ls \\\n  -l"), [{"op": ";", "cmd": "ls   -l"}])
        pieces = split_chain("mkdir -p d && cat <<'EOF' > d/a\none; two\nEOF\ncat d/a\ncat <<EOF >> d/a\nthree\nEOF")
        self.assertEqual(
            pieces,
            [
                {"op": ";", "cmd": "mkdir -p d"},
                {"op": "&&", "cmd": "cat <<'EOF' > d/a\none; two\nEOF"},
                {"op": ";", "cmd": "cat d/a"},
                {"op": ";", "cmd": "cat <<EOF >> d/a\nthree\nEOF"},
            ],
        )

    def test_variables_are_refused_instead_of_passed_as_text(self) -> None:
        for command in ('echo $HOME', 'echo "${NAME}"', 'grep "^$key=" file'):
            parsed, error = parse_pipeline_and_redirect(command)
            self.assertEqual(parsed, {}, command)
            self.assertIn("shell variables are not supported", error)
        for command in ("awk '{print $1}' f", "sed '$d' f", 'echo "costs $5"', "grep 'end$' f", "edit f --find '`x` $(y) $z' --replace ok"):
            parsed, error = parse_pipeline_and_redirect(command)
            self.assertIsNone(error, command)

    def test_merging_stderr_is_accepted(self) -> None:
        parsed, error = parse_pipeline_and_redirect("ls /nope 2>&1")
        self.assertIsNone(error)
        self.assertTrue(parsed["merge_stderr"])

    def test_rejects_stderr_redirect_with_explicit_error(self) -> None:
        parsed, error = parse_pipeline_and_redirect("cat a.txt 2> err.txt")
        self.assertEqual(parsed, {})
        self.assertEqual(
            error,
            "parse error: general 1>/2> redirects are not supported. "
            "Use `2>/dev/null` to discard stderr, `2>&1` to merge stderr into stdout, "
            "or remove the stderr redirect tail and run the main command directly.",
        )

    def test_rejects_command_substitution_with_explicit_error(self) -> None:
        parsed, error = parse_pipeline_and_redirect("echo $(pwd)")
        self.assertEqual(parsed, {})
        self.assertEqual(
            error,
            "parse error: command substitution is not supported; use plain commands only "
            "To pass $(...) or a backtick as text, put the argument in single quotes.",
        )

    def test_parse_here_string_into_stdin(self) -> None:
        parsed, error = parse_pipeline_and_redirect("grep demo <<< 'alpha demo beta'")
        self.assertIsNone(error)
        self.assertEqual(parsed["pipeline"], [["grep", "demo"]])
        self.assertEqual(parsed["stdin_text"], "alpha demo beta\n")

    def test_rejects_here_string_command_substitution_with_guidance(self) -> None:
        parsed, error = parse_pipeline_and_redirect("grep demo <<< $(cat file.txt)")
        self.assertEqual(parsed, {})
        self.assertEqual(
            error,
            "parse error: here-string command substitution is not supported. "
            "Use `cat <file> | <command>`, `echo <text> | <command>`, or `cat <<'EOF' | <command>` instead.",
        )

    def test_parse_edit_heredoc_into_stdin(self) -> None:
        parsed, error = parse_pipeline_and_redirect("edit /workspace/file.txt <<EOF\nhello\nEOF")
        self.assertIsNone(error)
        self.assertEqual(parsed["pipeline"], [["edit", "/workspace/file.txt"]])
        self.assertEqual(parsed["stdin_text"], "hello\n")

    def test_parse_patch_heredoc_into_stdin(self) -> None:
        parsed, error = parse_pipeline_and_redirect("patch --path /workspace/file.txt <<EOF\n@@ -1,1 +1,1 @@\n-old\n+new\nEOF")
        self.assertIsNone(error)
        self.assertEqual(parsed["pipeline"], [["patch", "--path", "/workspace/file.txt"]])
        self.assertEqual(parsed["stdin_text"], "@@ -1,1 +1,1 @@\n-old\n+new\n")

    def test_a_quoted_heredoc_body_is_content_not_shell(self) -> None:
        body = "Use `retry()` or $(nothing).\na || b, 2>err, &>all\n"
        parsed, error = parse_pipeline_and_redirect(f"cat <<'EOF' > /workspace/notes.md\n{body}EOF")
        self.assertIsNone(error)
        self.assertEqual(parsed["stdin_text"], body)
        self.assertEqual(parsed["redirect"]["path"], "/workspace/notes.md")

    def test_shell_syntax_on_the_heredoc_command_line_is_still_rejected(self) -> None:
        parsed, error = parse_pipeline_and_redirect("cat <<'EOF' > /workspace/$(pwd).md\nhello\nEOF")
        self.assertEqual(parsed, {})
        self.assertIn("parse error: command substitution is not supported; use plain commands only", error)

    def test_an_unquoted_heredoc_with_substitution_says_how_to_write_it_literally(self) -> None:
        parsed, error = parse_pipeline_and_redirect("cat <<EOF > /workspace/notes.md\nUse `retry()`.\nEOF")
        self.assertEqual(parsed, {})
        self.assertEqual(
            error,
            "parse error: the heredoc body contains $(...) or a backtick, and command substitution is not "
            "supported. To write that text as it is, quote the delimiter: <<'EOF' instead of <<EOF.",
        )
        parsed, error = parse_pipeline_and_redirect("cat <<EOF > /workspace/notes.md\na || b\nEOF")
        self.assertIsNone(error)
        self.assertEqual(parsed["stdin_text"], "a || b\n")

    def test_a_command_after_the_heredoc_terminator_is_named_in_the_error(self) -> None:
        parsed, error = parse_pipeline_and_redirect(
            "cat <<'EOF' > /workspace/a\none\nEOF\ncat /workspace/a"
        )
        self.assertEqual(parsed, {})
        self.assertEqual(
            error,
            "parse error: nothing may follow the heredoc terminator `EOF` in the same command. "
            "The heredoc was not written. Send it on its own, then `cat /workspace/a` as a separate command.",
        )

    def test_rejects_multiple_heredoc_write_blocks_in_one_raw_command(self) -> None:
        parsed, error = parse_pipeline_and_redirect(
            "cat <<'EOF' >| /workspace/a\none\nEOF\ncat <<'EOF' >| /workspace/b\ntwo\nEOF"
        )
        self.assertEqual(parsed, {})
        self.assertEqual(
            error,
            "parse error: multiple heredoc write blocks in a single raw command are not supported. "
            "Split them into two commands with `;` or `&&`. "
            "Template: `cat <<'EOF' >| /workspace/a ... EOF ; cat <<'EOF' >| /workspace/b ... EOF`",
        )


class QuotedOperatorTest(unittest.TestCase):
    """Text inside quotes is text, whatever it looks like: every step sees the same tokens."""

    def _argv(self, command: str):
        parsed, error = parse_pipeline_and_redirect(command)
        self.assertIsNone(error, command)
        return parsed

    def test_a_quoted_operator_is_an_argument(self) -> None:
        cases = {
            "grep '|' f": [["grep", "|", "f"]],
            "echo '>' x": [["echo", ">", "x"]],
            'echo ">>" x': [["echo", ">>", "x"]],
            "grep '<' f": [["grep", "<", "f"]],
            "echo '2>&1'": [["echo", "2>&1"]],
            "echo 'a 2>/dev/null b'": [["echo", "a 2>/dev/null b"]],
            "grep 'a || b' f": [["grep", "a || b", "f"]],
            "grep '&>' f": [["grep", "&>", "f"]],
            "echo 'a << b'": [["echo", "a << b"]],
            'echo "a <(b)" \'x & y\'': [["echo", "a <(b)", "x & y"]],
            "echo a\\|b \\> c": [["echo", "a|b", ">", "c"]],
            "cut -d'|' -f2 f | sort": [["cut", "-d|", "-f2", "f"], ["sort"]],
        }
        for command, pipeline in cases.items():
            with self.subTest(command=command):
                parsed = self._argv(command)
                self.assertEqual(parsed["pipeline"], pipeline)
                self.assertIsNone(parsed["redirect"])
                self.assertFalse(parsed["discard_stderr"] or parsed["merge_stderr"])

    def test_operators_outside_quotes_still_work_without_spaces(self) -> None:
        parsed = self._argv("cat a|sort>out")
        self.assertEqual((parsed["pipeline"], parsed["redirect"]["path"]), ([["cat", "a"], ["sort"]], "out"))
        parsed = self._argv("cat a 2>/dev/null | wc -l > out 2>&1")
        self.assertEqual(parsed["pipeline"], [["cat", "a"], ["wc", "-l"]])
        self.assertTrue(parsed["discard_stderr"] and parsed["merge_stderr"])
        parsed = self._argv("grep demo <<< 'a b' | sort")
        self.assertEqual((parsed["pipeline"], parsed["stdin_text"]), ([["grep", "demo"], ["sort"]], "a b\n"))

    def test_the_chain_is_split_outside_quotes_only(self) -> None:
        self.assertEqual(split_chain("echo 'a && b; c || d' && pwd"), [{"op": ";", "cmd": "echo 'a && b; c || d'"}, {"op": "&&", "cmd": "pwd"}])
        self.assertEqual(
            split_chain("echo 'x;y' && cat <<EOF > f\nbody; more\nEOF\npwd"),
            [{"op": ";", "cmd": "echo 'x;y'"}, {"op": "&&", "cmd": "cat <<EOF > f\nbody; more\nEOF"}, {"op": ";", "cmd": "pwd"}],
        )
        self.assertEqual(
            split_chain("cat a || cat <<'EOF'\nfallback\nEOF"),
            [{"op": ";", "cmd": "cat a"}, {"op": "||", "cmd": "cat <<'EOF'\nfallback\nEOF"}],
        )
        self.assertEqual(
            split_chain("cat <<'EOF' > a && echo ok\nbody\nEOF"),
            [{"op": ";", "cmd": "cat <<'EOF' > a\nbody\nEOF"}, {"op": "&&", "cmd": "echo ok"}],
        )
        self.assertEqual(split_chain("(\n echo a\n echo ')'\n) | sort; pwd"), [{"op": ";", "cmd": "(\n echo a\n echo ')'\n) | sort"}, {"op": ";", "cmd": "pwd"}])

    def test_what_is_not_supported_is_named(self) -> None:
        for command, kind in {
            "ls & pwd": "unsupported_background",
            "echo a | (cat)": "unsupported_group_position",
            "echo 'open": "shlex_error",
            "echo a 2>> err.log": "unsupported_general_stderr_redirect",
            "echo a >&2": "unsupported_general_stderr_redirect",
            'echo "$(pwd)"': "unsupported_command_substitution",
            "diff <(sort a) b": "unsupported_process_substitution",
        }.items():
            with self.subTest(command=command):
                from iruka_vfs.command_parser import parse_pipeline_and_redirect_detailed

                parsed, error = parse_pipeline_and_redirect_detailed(command)
                self.assertEqual((parsed, error.kind), ({}, kind))

    def test_escapes_inside_double_quotes_follow_the_shell(self) -> None:
        parsed = self._argv('echo "cost \\$5 for \\"x\\" at 10\\%" \'\\$5\'')
        self.assertEqual(parsed["pipeline"], [["echo", 'cost $5 for "x" at 10\\%', "\\$5"]])


if __name__ == "__main__":
    unittest.main()
