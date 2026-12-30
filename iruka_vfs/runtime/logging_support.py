from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from iruka_vfs import constants
from iruka_vfs.command_parser import split_chain
from iruka_vfs.models import VirtualCommandResult


def build_command_log(
    *,
    tenant_key: str,
    session_id: int,
    raw_cmd: str,
    agent: str | None,
    cwd: str,
    result: VirtualCommandResult,
    started_at: datetime,
    ended_at: datetime,
) -> dict[str, Any]:
    """Capture the completed command before any response-only rendering or publication."""
    stdout, stdout_meta = truncate_for_log(result.stdout, constants.VFS_COMMAND_LOG_MAX_STDOUT_CHARS)
    stderr, stderr_meta = truncate_for_log(result.stderr, constants.VFS_COMMAND_LOG_MAX_STDERR_CHARS)
    artifacts = prepare_artifacts_for_log(
        {**(result.artifacts or {}), "cwd": cwd},
        max_chars=constants.VFS_COMMAND_LOG_MAX_ARTIFACT_CHARS,
    )
    artifacts["logging"] = {"stdout": stdout_meta, "stderr": stderr_meta}
    # PostgreSQL TEXT has no representation for NUL. Keep the actual shell
    # stream unchanged and use the same visible separator as the output log.
    logged_cmd = raw_cmd.replace("\0", "\u2400")
    return {
        "tenant_id": tenant_key,
        "session_id": session_id,
        "raw_cmd": logged_cmd,
        "parsed_json": {"segments": split_chain(logged_cmd), **({"agent": agent} if agent else {})},
        "exit_code": result.exit_code,
        "stdout_text": stdout,
        "stderr_text": stderr,
        "artifacts_json": artifacts,
        "started_at": started_at,
        "ended_at": ended_at,
    }


def summarize_artifacts_for_log(value: Any, *, depth: int = 0) -> Any:
    if depth >= 3:
        return {"truncated": True, "reason": "max_depth"}
    if isinstance(value, dict):
        summary: dict[str, Any] = {}
        for key in (
            "path",
            "op",
            "version",
            "replacements",
            "patch_id",
            "match_count",
            "count",
            "source",
            "pattern",
            "cwd",
            "created",
            "existing",
            "files",
            "conflicts",
            "results",
            "pipeline",
            "redirect",
            "logging",
        ):
            if key not in value:
                continue
            item = value[key]
            if key in {"created", "existing", "files"} and isinstance(item, list):
                summary[key] = {"count": len(item)}
            elif key == "results" and isinstance(item, list):
                summary[key] = [
                    {
                        "cmd": entry.get("cmd"),
                        "exit_code": entry.get("exit_code"),
                    }
                    for entry in item[:8]
                    if isinstance(entry, dict)
                ]
                if len(item) > 8:
                    summary["results_truncated"] = len(item) - 8
            elif key == "pipeline" and isinstance(item, list):
                summary[key] = [
                    {
                        "argv0": (entry.get("argv") or [""])[0] if isinstance(entry, dict) else "",
                        "exit_code": entry.get("exit_code") if isinstance(entry, dict) else None,
                    }
                    for entry in item[:8]
                ]
                if len(item) > 8:
                    summary["pipeline_truncated"] = len(item) - 8
            elif key == "redirect" and isinstance(item, dict):
                summary[key] = {k: item.get(k) for k in ("path", "op", "version") if k in item}
            elif key == "logging" and isinstance(item, dict):
                summary[key] = item
            elif key == "conflicts" and isinstance(item, list):
                summary[key] = {"count": len(item)}
            else:
                summary[key] = summarize_artifacts_for_log(item, depth=depth + 1)
        return summary
    if isinstance(value, list):
        return {"count": len(value)}
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(type(value).__name__)


def _normalize_nul(value: Any) -> Any:
    """PostgreSQL JSONB also rejects NUL inside strings, including nested command text."""
    if isinstance(value, str):
        return value.replace("\0", "\u2400")
    if isinstance(value, list):
        return [_normalize_nul(item) for item in value]
    if isinstance(value, dict):
        return {key: _normalize_nul(item) for key, item in value.items()}
    return value


def prepare_artifacts_for_log(artifacts: dict[str, Any], *, max_chars: int) -> dict[str, Any]:
    summarized = summarize_artifacts_for_log(artifacts)
    encoded = json.dumps(summarized, ensure_ascii=False)
    if len(encoded) <= max_chars:
        return _normalize_nul(summarized) if r"\u0000" in encoded else summarized
    # Never retain the unbounded original command in the truncated summary.
    # The complete input and parsed segments have dedicated columns.
    return {
        "truncated": True,
        "original_chars": len(encoded),
        "max_chars": max_chars,
        "summary": {
            "exit_codes": [item.get("exit_code") for item in summarized.get("results") or [] if isinstance(item, dict)]
        },
    }


def truncate_for_log(text_value: str, limit: int) -> tuple[str, dict[str, Any]]:
    # PostgreSQL TEXT cannot store NUL. Keep the separator visible in the
    # command log without altering the stream returned to the caller.
    normalized = (text_value or "").replace("\0", "\u2400")
    safe_limit = max(int(limit), 0)
    original_len = len(normalized)
    if original_len <= safe_limit or safe_limit <= 0:
        if safe_limit <= 0 and original_len > 0:
            return "", {"truncated": True, "original_length": original_len, "stored_length": 0}
        return normalized, {"truncated": False, "original_length": original_len, "stored_length": original_len}

    suffix = f"\n...[truncated {original_len - safe_limit} chars]"
    if safe_limit <= len(suffix):
        clipped = normalized[:safe_limit]
    else:
        clipped = normalized[: safe_limit - len(suffix)] + suffix
    return clipped, {"truncated": True, "original_length": original_len, "stored_length": len(clipped)}

