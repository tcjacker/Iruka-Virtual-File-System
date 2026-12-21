"""Model adapters. Each one holds a conversation and returns the model's next move.

- ``ScriptedProvider``: replays a task's reference solution. No model, no key.
- ``AnthropicProvider``: Claude through the official ``anthropic`` SDK (``pip install anthropic``).
- ``OpenAIResponsesProvider``: OpenAI's ``/responses`` endpoint, over the standard library.
- ``OpenAICompatibleProvider``: any ``/chat/completions`` endpoint with tool calling
  (OpenRouter, DeepSeek, a local server, ...), over the standard library.

Third-party packages are imported inside the adapters, so the reference run needs none.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Protocol

SYSTEM_PROMPT = (
    "You work in a virtual workspace through the `bash` tool. It is not a real shell: it "
    "supports a small set of file commands, and `help` lists them. All files are under "
    "/workspace. Do what the user asks, then reply with a short final answer and no tool call."
)

BASH_TOOL_DESCRIPTION = (
    "Run one command line in the virtual workspace shell and return its exit code, stdout and stderr."
)
BASH_TOOL_SCHEMA = {
    "type": "object",
    "properties": {"command": {"type": "string", "description": "The command line to run."}},
    "required": ["command"],
    "additionalProperties": False,
}


class ProviderError(RuntimeError):
    """The model call failed, or the model declined; the run is recorded as an error."""


@dataclass
class ToolCall:
    id: str
    command: str


@dataclass
class Turn:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0


class Provider(Protocol):
    label: str

    def start(self, task_prompt: str) -> Turn: ...

    def reply(self, results: list[tuple[str, str]]) -> Turn:
        """Send the tool results (call id, text) and get the next turn."""


class ScriptedProvider:
    """One command per turn from a fixed list, then the fixed answer."""

    label = "reference"

    def __init__(self, commands: tuple[str, ...], answer: str = "") -> None:
        self._commands = list(commands)
        self._answer = answer
        self._last_stdout = ""

    def _next(self) -> Turn:
        if self._commands:
            return Turn(tool_calls=[ToolCall(id=f"call-{len(self._commands)}", command=self._commands.pop(0))])
        return Turn(text=self._answer or "Done.")

    def start(self, task_prompt: str) -> Turn:
        return self._next()

    def reply(self, results: list[tuple[str, str]]) -> Turn:
        return self._next()


class AnthropicProvider:
    def __init__(self, model: str, *, effort: str | None = None, max_tokens: int = 16000) -> None:
        try:
            import anthropic
        except ImportError as exc:
            raise ProviderError("the anthropic provider needs the SDK: pip install anthropic") from exc
        self._anthropic = anthropic
        # Credentials come from the environment (ANTHROPIC_API_KEY, or an `ant auth login` profile).
        self._client = anthropic.Anthropic()
        self._model = model
        self._effort = effort
        self._max_tokens = max_tokens
        self._messages: list[dict[str, Any]] = []
        self.label = model if not effort else f"{model} ({effort})"

    def _call(self) -> Turn:
        anthropic = self._anthropic
        request: dict[str, Any] = {
            "model": self._model,
            "max_tokens": self._max_tokens,
            "system": SYSTEM_PROMPT,
            "tools": [{"name": "bash", "description": BASH_TOOL_DESCRIPTION, "input_schema": BASH_TOOL_SCHEMA}],
            "messages": self._messages,
        }
        if self._effort:
            request["output_config"] = {"effort": self._effort}
        try:
            response = self._client.messages.create(**request)
        except anthropic.NotFoundError as exc:
            raise ProviderError(f"unknown model or endpoint: {exc.message}") from exc
        except anthropic.RateLimitError as exc:
            raise ProviderError("rate limited after the SDK's retries") from exc
        except anthropic.APIStatusError as exc:
            raise ProviderError(f"API error {exc.status_code}: {exc.message}") from exc
        except anthropic.APIConnectionError as exc:
            raise ProviderError(f"could not reach the API: {exc}") from exc
        if response.stop_reason == "refusal":
            raise ProviderError("the model declined the request (stop_reason: refusal)")
        if response.stop_reason == "max_tokens":
            raise ProviderError("the reply was cut off at max_tokens")
        # The whole content goes back, thinking blocks included: the API needs them unchanged.
        self._messages.append({"role": "assistant", "content": response.content})
        turn = Turn(input_tokens=_usage_input(response.usage), output_tokens=int(response.usage.output_tokens or 0))
        for block in response.content:
            if block.type == "text":
                turn.text += block.text
            elif block.type == "tool_use":
                command = block.input.get("command") if isinstance(block.input, dict) else None
                turn.tool_calls.append(ToolCall(id=block.id, command=str(command or "")))
        return turn

    def start(self, task_prompt: str) -> Turn:
        self._messages = [{"role": "user", "content": task_prompt}]
        return self._call()

    def reply(self, results: list[tuple[str, str]]) -> Turn:
        self._messages.append(
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": call_id, "content": text} for call_id, text in results
                ],
            }
        )
        return self._call()


def _usage_input(usage: Any) -> int:
    """All input tokens, cached or not."""
    return sum(
        int(getattr(usage, name, 0) or 0)
        for name in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    )


def _post_json(url: str, key: str, body: dict[str, Any], timeout: float) -> dict[str, Any]:
    """POST with a bearer key; retries what a retry can fix, raises ProviderError otherwise."""
    data = json.dumps(body).encode("utf-8")
    last = ""
    for attempt in range(4):
        request = urllib.request.Request(
            url,
            data=data,
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "User-Agent": "agent-task-benchmark",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            last = f"HTTP {exc.code}: {detail}"
            if exc.code not in (408, 429, 500, 502, 503, 504):
                break
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last = f"{type(exc).__name__}: {exc}"
        time.sleep(2.0 * (attempt + 1))
    raise ProviderError(last)


class OpenAICompatibleProvider:
    def __init__(
        self,
        model: str,
        *,
        base_url: str,
        api_key_env: str,
        timeout: float = 180.0,
        extra_body: dict[str, Any] | None = None,
    ) -> None:
        key = os.environ.get(api_key_env, "")
        if not key:
            raise ProviderError(f"environment variable {api_key_env} is not set")
        self._key = key
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._model = model
        self._timeout = timeout
        self._extra_body = dict(extra_body or {})
        self._messages: list[dict[str, Any]] = []
        self.label = model

    def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        return _post_json(self._url, self._key, body, self._timeout)

    def _call(self) -> Turn:
        body = {
            "model": self._model,
            "messages": self._messages,
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "bash",
                        "description": BASH_TOOL_DESCRIPTION,
                        "parameters": BASH_TOOL_SCHEMA,
                    },
                }
            ],
            **self._extra_body,
        }
        payload = self._post(body)
        if payload.get("error"):
            raise ProviderError(str(payload["error"])[:300])
        choices = payload.get("choices") or []
        if not choices:
            raise ProviderError(f"no choices in the response: {str(payload)[:300]}")
        message = dict(choices[0].get("message") or {})
        # Sent back as received, so provider-specific reasoning fields survive the round trip.
        self._messages.append({key: value for key, value in message.items() if value is not None})
        usage = payload.get("usage") or {}
        turn = Turn(
            text=str(message.get("content") or ""),
            input_tokens=int(usage.get("prompt_tokens") or 0),
            output_tokens=int(usage.get("completion_tokens") or 0),
        )
        for call in message.get("tool_calls") or []:
            arguments = (call.get("function") or {}).get("arguments") or "{}"
            try:
                command = json.loads(arguments).get("command", "")
            except (json.JSONDecodeError, AttributeError):
                command = ""
            turn.tool_calls.append(ToolCall(id=str(call.get("id") or ""), command=str(command or "")))
        return turn

    def start(self, task_prompt: str) -> Turn:
        self._messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": task_prompt},
        ]
        return self._call()

    def reply(self, results: list[tuple[str, str]]) -> Turn:
        for call_id, text in results:
            self._messages.append({"role": "tool", "tool_call_id": call_id, "content": text})
        return self._call()


class OpenAIResponsesProvider:
    """OpenAI's ``/responses`` endpoint, which its reasoning models require for tool calls.

    The conversation is replayed in full on every request (``store: false``), with the
    model's output items passed back unchanged, reasoning items included.
    """

    def __init__(
        self,
        model: str,
        *,
        base_url: str = "https://api.openai.com/v1",
        api_key_env: str = "OPENAI_API_KEY",
        effort: str | None = None,
        timeout: float = 300.0,
    ) -> None:
        key = os.environ.get(api_key_env, "")
        if not key:
            raise ProviderError(f"environment variable {api_key_env} is not set")
        self._key = key
        self._url = base_url.rstrip("/") + "/responses"
        self._model = model
        self._effort = effort
        self._timeout = timeout
        self._input: list[dict[str, Any]] = []
        self.label = model if not effort else f"{model} ({effort})"

    def _call(self) -> Turn:
        body: dict[str, Any] = {
            "model": self._model,
            "instructions": SYSTEM_PROMPT,
            "input": self._input,
            "tools": [
                {
                    "type": "function",
                    "name": "bash",
                    "description": BASH_TOOL_DESCRIPTION,
                    "parameters": BASH_TOOL_SCHEMA,
                    "strict": True,
                }
            ],
            "store": False,
            # Without stored responses, reasoning has to travel with the conversation.
            "include": ["reasoning.encrypted_content"],
        }
        if self._effort:
            body["reasoning"] = {"effort": self._effort}
        payload = _post_json(self._url, self._key, body, self._timeout)
        if payload.get("error"):
            raise ProviderError(str(payload["error"])[:300])
        if payload.get("status") == "incomplete":
            raise ProviderError(f"the reply was cut off: {payload.get('incomplete_details')}")
        usage = payload.get("usage") or {}
        turn = Turn(
            input_tokens=int(usage.get("input_tokens") or 0), output_tokens=int(usage.get("output_tokens") or 0)
        )
        for item in payload.get("output") or []:
            self._input.append(item)
            if item.get("type") == "function_call":
                try:
                    command = json.loads(item.get("arguments") or "{}").get("command", "")
                except (json.JSONDecodeError, AttributeError):
                    command = ""
                turn.tool_calls.append(ToolCall(id=str(item.get("call_id") or ""), command=str(command or "")))
            elif item.get("type") == "message":
                for part in item.get("content") or []:
                    if part.get("type") == "output_text":
                        turn.text += str(part.get("text") or "")
                    elif part.get("type") == "refusal":
                        raise ProviderError("the model declined the request")
        return turn

    def start(self, task_prompt: str) -> Turn:
        self._input = [{"role": "user", "content": task_prompt}]
        return self._call()

    def reply(self, results: list[tuple[str, str]]) -> Turn:
        for call_id, text in results:
            self._input.append({"type": "function_call_output", "call_id": call_id, "output": text})
        return self._call()


OPENAI_COMPATIBLE_PRESETS = {
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
    "deepseek": ("https://api.deepseek.com", "DEEPSEEK_API_KEY"),
}
