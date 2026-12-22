from __future__ import annotations

import json
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from unittest.mock import patch

from benchmarks.agent_tasks import environment, providers
from benchmarks.agent_tasks.report import summarise, to_markdown
from benchmarks.agent_tasks.runner import classify_failure, run_suite, run_task
from benchmarks.agent_tasks.tasks import TASKS, TASKS_BY_ID


class _BenchmarkCase(unittest.TestCase):
    def setUp(self) -> None:
        # Other test classes configure the library for their own profile.
        environment.reset_configuration()
        self.addCleanup(environment.reset_configuration)


class TaskSetTest(_BenchmarkCase):
    """Every task is solvable with today's commands, and its check tells done from not done."""

    def test_task_ids_are_unique(self) -> None:
        self.assertEqual(len(TASKS_BY_ID), len(TASKS))

    def test_the_untouched_workspace_does_not_pass(self) -> None:
        for task in TASKS:
            with self.subTest(task=task.id):
                self.assertTrue(task.check(dict(task.files), "", dict(task.files)))

    def test_the_reference_solution_passes_without_a_failed_command(self) -> None:
        for task in TASKS:
            with self.subTest(task=task.id):
                provider = providers.ScriptedProvider(task.reference, task.reference_answer)
                with self.assertNoLogs("iruka_vfs", level="ERROR"):
                    result = run_task(task, provider)
                self.assertEqual(result.failures, [])
                self.assertEqual(result.error, "")
                self.assertTrue(result.clean)
                self.assertEqual(len(result.commands), len(task.reference))

    def test_the_reference_solution_passes_with_compact_guidance(self) -> None:
        task = TASKS_BY_ID["follow_brief"]
        result = run_task(task, providers.ScriptedProvider(task.reference), guidance="compact")
        self.assertTrue(result.clean, result.failures)

    def test_a_change_outside_the_task_fails_it(self) -> None:
        task = TASKS_BY_ID["locate_and_edit"]
        commands = (*task.reference, "echo stray > /workspace/stray.txt")
        result = run_task(task, providers.ScriptedProvider(commands))
        self.assertFalse(result.passed)
        self.assertIn("/workspace/stray.txt was created", result.failures)

    def test_a_wrong_answer_fails_a_question_task(self) -> None:
        task = TASKS_BY_ID["count_matches"]
        self.assertFalse(run_task(task, providers.ScriptedProvider(task.reference, "There are 16.")).passed)
        self.assertTrue(run_task(task, providers.ScriptedProvider(task.reference, "There are 6.")).passed)


class ScoringTest(_BenchmarkCase):
    def test_a_recovered_mistake_passes_but_is_not_clean(self) -> None:
        task = TASKS_BY_ID["locate_and_edit"]
        commands = ("cat /workspace/settings.md", "python fix.py /workspace/projects/atlas/config/settings.md",
                    *task.reference)
        with self.assertLogs("iruka_vfs", level="ERROR"):
            result = run_task(task, providers.ScriptedProvider(commands))
        self.assertTrue(result.passed)
        self.assertFalse(result.clean)
        self.assertEqual(result.failed_commands, 2)
        self.assertEqual([record.kind for record in result.commands], ["path", "syntax", ""])

        summary = summarise([result])
        self.assertEqual((summary["passed"], summary["clean"], summary["failed_commands"]), (1, 0, 2))
        self.assertEqual(summary["failed_by_kind"], {"path": 1, "syntax": 1})
        self.assertEqual(summary["extra_commands_per_passed_run"], 2.0)
        self.assertIn("| locate_and_edit | path discovery | pass | 3 (1) | 2 (path, syntax) |",
                      to_markdown("m", [result], guidance="full", repeats=1))

    def test_overwrite_refusal_is_its_own_kind(self) -> None:
        task = TASKS_BY_ID["overwrite_file"]
        with self.assertLogs("iruka_vfs", level="ERROR"):
            result = run_task(task, providers.ScriptedProvider(("echo x > /workspace/notes/status.md",)))
        self.assertEqual(result.commands[0].kind, "overwrite")
        self.assertFalse(result.passed)

    def test_a_model_that_never_answers_is_stopped(self) -> None:
        task = TASKS_BY_ID["append_line"]
        result = run_task(task, providers.ScriptedProvider(("pwd",) * 50), max_turns=5)
        self.assertIn("within 5 turns", result.error)
        self.assertFalse(result.passed)
        self.assertEqual(len(result.commands), 4)

    def test_a_provider_error_is_recorded_and_the_suite_goes_on(self) -> None:
        class Broken:
            label = "broken"

            def start(self, task_prompt):
                raise providers.ProviderError("HTTP 500")

        tasks = [TASKS_BY_ID["append_line"], TASKS_BY_ID["merge_sorted"]]
        results = run_suite(tasks, lambda task: Broken())
        self.assertEqual([result.error for result in results], ["HTTP 500", "HTTP 500"])
        self.assertEqual(summarise(results)["errors"], 2)

    def test_full_guidance_shows_the_outline_and_compact_does_not(self) -> None:
        result = {"exit_code": 1, "stdout": "", "stderr": "no", "cwd": "/workspace",
                  "workspace_outline": "/\n└── workspace/", "discovery_hint": "use find"}
        full = json.loads(environment.tool_result_text(result, guidance="full"))
        compact = json.loads(environment.tool_result_text(result, guidance="compact"))
        self.assertEqual(full["discovery_hint"], "use find")
        self.assertIn("workspace_outline", full)
        self.assertEqual(sorted(compact), ["cwd", "exit_code", "stderr", "stdout"])

    def test_failure_kinds(self) -> None:
        cases = [
            ("grep -l x /workspace/a.md", 1, "", "no_match"),
            ("cat /workspace/a.md", 1, "", "other"),
            ("edit a --find x --replace y", 1, "edit: target text not found", "edit_miss"),
            ("echo x >> /workspace/a.log", 1, "redirect: /workspace/a.log would create a new root-level file", "path"),
            ("rm a b", 1, "rm: require exactly one file path", "syntax"),
            ("printf x", 127, "unsupported command: printf. Try: help", "syntax"),
            ("x", 2, "parse error: command substitution is not supported", "syntax"),
            ("echo x > a", 1, "redirect: file already exists: /workspace/a", "overwrite"),
            ("cat /workspace/a.txt; rg -n word /workspace", 1, "", "no_match"),
            ("help && diff /workspace/a /workspace/b", 1, "", "no_match"),
            ("mv /workspace/a /workspace/b\nfind /workspace -name '*.txt'", 1, "", "no_match"),
            ("grep word /workspace/a.txt && cp /workspace/a /workspace/b", 1, "", "other"),
        ]
        for command, exit_code, stderr, kind in cases:
            with self.subTest(command=command):
                self.assertEqual(classify_failure(command, {"exit_code": exit_code, "stderr": stderr}), kind)

    def test_a_search_that_finds_nothing_does_not_spoil_a_clean_run(self) -> None:
        task = TASKS_BY_ID["find_clause"]
        commands = ("grep -l 'force majeure' /workspace/contracts/2023/office-lease.md", *task.reference)
        result = run_task(task, providers.ScriptedProvider(commands, task.reference_answer))
        self.assertEqual(result.commands[0].kind, "no_match")
        self.assertTrue(result.clean)


class _ChatHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append((self.path, self.headers.get("Authorization"), body))
        reply = self.server.replies.pop(0)
        if isinstance(reply, int):
            self.send_response(reply)
            self.end_headers()
            self.wfile.write(b"busy")
            return
        data = json.dumps(reply).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args) -> None:
        pass


class OpenAICompatibleProviderTest(_BenchmarkCase):
    def _server(self, replies: list) -> HTTPServer:
        server = HTTPServer(("127.0.0.1", 0), _ChatHandler)
        server.requests, server.replies = [], list(replies)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def _provider(self, server: HTTPServer) -> providers.OpenAICompatibleProvider:
        with patch.dict("os.environ", {"BENCH_TEST_KEY": "test-key"}):
            return providers.OpenAICompatibleProvider(
                "some/model", base_url=f"http://127.0.0.1:{server.server_port}/v1/", api_key_env="BENCH_TEST_KEY"
            )

    def test_a_task_runs_over_the_chat_completions_protocol(self) -> None:
        task = TASKS_BY_ID["append_line"]
        call = {"id": "c1", "type": "function",
                "function": {"name": "bash", "arguments": json.dumps({"command": task.reference[0]})}}
        server = self._server([
            {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [call],
                                      "reasoning_content": "think"}}],
             "usage": {"prompt_tokens": 100, "completion_tokens": 20}},
            {"choices": [{"message": {"role": "assistant", "content": "Appended."}}],
             "usage": {"prompt_tokens": 150, "completion_tokens": 5}},
        ])
        result = run_task(task, self._provider(server))
        self.assertTrue(result.clean, result.failures or result.error)
        self.assertEqual((result.input_tokens, result.output_tokens, result.answer), (250, 25, "Appended."))

        (path, auth, first), (_, _, second) = server.requests
        self.assertEqual((path, auth), ("/v1/chat/completions", "Bearer test-key"))
        self.assertEqual([message["role"] for message in first["messages"]], ["system", "user"])
        self.assertEqual(first["tools"][0]["function"]["name"], "bash")
        assistant, tool = second["messages"][2:]
        self.assertEqual(assistant["reasoning_content"], "think")  # sent back as received
        self.assertNotIn("content", assistant)
        self.assertEqual((tool["role"], tool["tool_call_id"]), ("tool", "c1"))
        self.assertEqual(json.loads(tool["content"])["exit_code"], 0)

    def test_a_busy_endpoint_is_retried_and_a_bad_request_is_not(self) -> None:
        server = self._server([503, {"choices": [{"message": {"role": "assistant", "content": "hi"}}]}, 400])
        provider = self._provider(server)
        with patch.object(providers.time, "sleep"):
            self.assertEqual(provider.start("task").text, "hi")
            with self.assertRaisesRegex(providers.ProviderError, "HTTP 400"):
                provider.reply([])
        self.assertEqual(len(server.requests), 3)

    def test_a_missing_key_is_reported_by_variable_name(self) -> None:
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaisesRegex(providers.ProviderError, "BENCH_MISSING_KEY is not set"):
                providers.OpenAICompatibleProvider("m", base_url="http://x", api_key_env="BENCH_MISSING_KEY")


class OpenAIResponsesProviderTest(OpenAICompatibleProviderTest):
    def test_a_task_runs_over_the_responses_protocol(self) -> None:
        task = TASKS_BY_ID["append_line"]
        reasoning = {"type": "reasoning", "id": "rs_1", "encrypted_content": "opaque"}
        call = {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "bash",
                "arguments": json.dumps({"command": task.reference[0]})}
        message = {"type": "message", "role": "assistant",
                   "content": [{"type": "output_text", "text": "Appended."}]}
        server = self._server([
            {"status": "completed", "output": [reasoning, call], "usage": {"input_tokens": 100, "output_tokens": 20}},
            {"status": "completed", "output": [message], "usage": {"input_tokens": 150, "output_tokens": 5}},
        ])
        with patch.dict("os.environ", {"BENCH_TEST_KEY": "test-key"}):
            provider = providers.OpenAIResponsesProvider(
                "some-model", base_url=f"http://127.0.0.1:{server.server_port}/v1", api_key_env="BENCH_TEST_KEY",
                effort="low",
            )
        result = run_task(task, provider)
        self.assertTrue(result.clean, result.failures or result.error)
        self.assertEqual((result.input_tokens, result.output_tokens, result.answer), (250, 25, "Appended."))

        (path, auth, first), (_, _, second) = server.requests
        self.assertEqual((path, auth), ("/v1/responses", "Bearer test-key"))
        self.assertEqual(first["input"], [{"role": "user", "content": task.prompt}])
        self.assertEqual(first["tools"][0]["name"], "bash")
        self.assertEqual((first["store"], first["reasoning"]), (False, {"effort": "low"}))
        # The model's items go back unchanged, then the tool output.
        self.assertEqual(second["input"][1:3], [reasoning, call])
        output = second["input"][3]
        self.assertEqual((output["type"], output["call_id"]), ("function_call_output", "call_1"))
        self.assertEqual(json.loads(output["output"])["exit_code"], 0)

    def test_a_cut_off_reply_is_an_error(self) -> None:
        server = self._server([{"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}}])
        with patch.dict("os.environ", {"BENCH_TEST_KEY": "test-key"}):
            provider = providers.OpenAIResponsesProvider(
                "m", base_url=f"http://127.0.0.1:{server.server_port}/v1", api_key_env="BENCH_TEST_KEY"
            )
        result = run_task(TASKS_BY_ID["append_line"], provider)
        self.assertIn("cut off", result.error)


class AnthropicProviderTest(_BenchmarkCase):
    """The adapter against a stand-in for the SDK: request shape and what is sent back."""

    def _fake_sdk(self, responses: list):
        calls: list[dict] = []

        class Messages:
            def create(self, **request):
                calls.append({**request, "messages": list(request["messages"])})
                return responses.pop(0)

        class Error(Exception):
            pass

        sdk = SimpleNamespace(
            Anthropic=lambda: SimpleNamespace(messages=Messages()),
            NotFoundError=Error, RateLimitError=Error, APIStatusError=Error, APIConnectionError=Error,
        )
        return sdk, calls

    def _response(self, content: list, stop_reason: str = "end_turn"):
        usage = SimpleNamespace(input_tokens=10, cache_read_input_tokens=90, cache_creation_input_tokens=0,
                                output_tokens=7)
        return SimpleNamespace(content=content, stop_reason=stop_reason, usage=usage)

    def test_a_task_runs_and_the_assistant_content_goes_back_unchanged(self) -> None:
        task = TASKS_BY_ID["append_line"]
        thinking = SimpleNamespace(type="thinking", thinking="", signature="sig")
        tool_use = SimpleNamespace(type="tool_use", id="toolu_1", name="bash", input={"command": task.reference[0]})
        first = self._response([thinking, tool_use], "tool_use")
        second = self._response([SimpleNamespace(type="text", text="Appended.")])
        sdk, calls = self._fake_sdk([first, second])
        with patch.dict(sys.modules, {"anthropic": sdk}):
            provider = providers.AnthropicProvider("claude-test", effort="low")
            result = run_task(task, provider)
        self.assertTrue(result.clean, result.failures or result.error)
        self.assertEqual((result.input_tokens, result.output_tokens), (200, 14))
        self.assertEqual(provider.label, "claude-test (low)")

        self.assertEqual(calls[0]["output_config"], {"effort": "low"})
        self.assertNotIn("thinking", calls[0])
        self.assertNotIn("tool_choice", calls[0])
        self.assertEqual(calls[0]["tools"][0]["name"], "bash")
        _, assistant, results = calls[1]["messages"]
        self.assertIs(assistant["content"], first.content)
        self.assertEqual(results["role"], "user")
        self.assertEqual((results["content"][0]["type"], results["content"][0]["tool_use_id"]),
                         ("tool_result", "toolu_1"))

    def test_a_refusal_is_an_error_not_an_answer(self) -> None:
        sdk, _ = self._fake_sdk([self._response([], "refusal")])
        with patch.dict(sys.modules, {"anthropic": sdk}):
            result = run_task(TASKS_BY_ID["append_line"], providers.AnthropicProvider("claude-test"))
        self.assertIn("declined", result.error)
        self.assertFalse(result.passed)

    def test_the_sdk_is_only_needed_for_this_provider(self) -> None:
        with patch.dict(sys.modules, {"anthropic": None}):
            with self.assertRaisesRegex(providers.ProviderError, "pip install anthropic"):
                providers.AnthropicProvider("claude-test")


class CommandLineTest(_BenchmarkCase):
    def test_the_reference_run_writes_both_reports(self) -> None:
        import contextlib
        import io
        import tempfile
        from pathlib import Path

        from benchmarks.agent_tasks.__main__ import main

        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()) as out:
            code = main(["--tasks", "append_line,find_clause", "--out", directory])
            written = sorted(path.suffix for path in Path(directory).iterdir())
            report = json.loads(next(Path(directory).glob("*.json")).read_text())
        self.assertEqual(code, 0)
        self.assertEqual(written, [".json", ".md"])
        self.assertEqual(report["summary"]["clean"], 2)
        self.assertIn("passed 2/2", out.getvalue())

    def test_a_model_is_required_for_a_real_provider(self) -> None:
        import contextlib
        import io

        from benchmarks.agent_tasks.__main__ import main

        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(["--provider", "openrouter"]), 2)
        self.assertIn("--model is required", err.getvalue())
