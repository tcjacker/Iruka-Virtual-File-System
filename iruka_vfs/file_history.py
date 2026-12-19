"""Earlier versions of workspace files, kept in the live mirror.

History is working memory, not an archive: it lives with the mirror in the state store,
is not written to the repository, and goes away when the workspace is closed, its mirror
expires, or the mirror is rebuilt from the repository.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from iruka_vfs import constants


def record_file_version(mirror, node_id: int, *, version_no: int, content: str) -> None:
    """Remember ``content`` as version ``version_no`` of a file that is about to change."""
    max_versions = int(constants.VFS_FILE_HISTORY_MAX_VERSIONS)
    max_chars = int(constants.VFS_FILE_HISTORY_MAX_CHARS)
    if max_versions <= 0:
        return
    if max_chars > 0 and len(content) > max_chars:
        return
    entries = mirror.file_history.setdefault(int(node_id), [])
    entries.append(
        {
            "version": int(version_no),
            "content": str(content),
            "replaced_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
    )
    del entries[: max(len(entries) - max_versions, 0)]
    _trim_total(mirror, max_chars)
    mirror.history_dirty = True


def _trim_total(mirror, max_chars: int) -> None:
    if max_chars <= 0:
        return
    total = sum(len(entry["content"]) for entries in mirror.file_history.values() for entry in entries)
    while total > max_chars:
        # Drop the oldest entry of the whole workspace first.
        node_id = min(
            (node_id for node_id, entries in mirror.file_history.items() if entries),
            key=lambda node_id: mirror.file_history[node_id][0]["replaced_at"],
        )
        total -= len(mirror.file_history[node_id].pop(0)["content"])
        if not mirror.file_history[node_id]:
            del mirror.file_history[node_id]


def drop_file_history(mirror, node_id: int) -> None:
    if mirror.file_history.pop(int(node_id), None) is not None:
        mirror.history_dirty = True


def remap_file_history(mirror, remap: dict[int, int]) -> None:
    """Follow a checkpoint that replaced temporary node ids with real ones."""
    moved = [(temp_id, real_id) for temp_id, real_id in remap.items() if temp_id in mirror.file_history]
    for temp_id, real_id in moved:
        mirror.file_history[int(real_id)] = mirror.file_history.pop(temp_id)
    if moved:
        mirror.history_dirty = True


def file_versions(mirror, node) -> list[dict[str, Any]]:
    """Newest first: the current version, then the remembered ones."""
    current = str(node.content_text or "")
    versions: list[dict[str, Any]] = [
        {"version": int(node.version_no or 1), "current": True, "chars": len(current), "content": current}
    ]
    for entry in reversed(mirror.file_history.get(int(node.id), [])):
        versions.append(
            {
                "version": int(entry["version"]),
                "current": False,
                "chars": len(entry["content"]),
                "replaced_at": entry.get("replaced_at"),
                "content": entry["content"],
            }
        )
    return versions


def serialize_file_history(mirror) -> str:
    live = {str(node_id): entries for node_id, entries in mirror.file_history.items() if entries and node_id in mirror.nodes}
    return json.dumps(live, ensure_ascii=False) if live else ""


def deserialize_file_history(raw_value: str | None) -> dict[int, list[dict[str, Any]]]:
    if not raw_value:
        return {}
    try:
        payload = dict(json.loads(raw_value))
    except (TypeError, ValueError):
        return {}
    return {int(node_id): list(entries or []) for node_id, entries in payload.items()}


__all__ = [
    "deserialize_file_history",
    "drop_file_history",
    "file_versions",
    "record_file_version",
    "remap_file_history",
    "serialize_file_history",
]
