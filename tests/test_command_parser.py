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
            "Supported forms are `|| true`, `|| :`, and `|| help`. "
            "Otherwise remove the `|| ...` tail and run the main command directly, or rewrite it as `;` / `&&` explicitly.",
        )

    def test_rejects_input_redirect_with_explicit_error(self) -> None:
        parsed, error = parse_pipeline_and_redirect("cat < input.txt")
        self.assertEqual(parsed, {})
        self.assertEqual(error, "parse error: input redirect < is not supported")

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
            "parse error: command substitution is not supported; use plain commands only",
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
        self.assertEqual(error, "parse error: command substitution is not supported; use plain commands only")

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


if __name__ == "__main__":
    unittest.main()
