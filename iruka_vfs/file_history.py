"""Bounded earlier versions, staged for SQL in sync mode or kept in the live mirror."""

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
    entry = {
        "version": int(version_no),
        "content": str(content),
        "replaced_at": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
    }
    if mirror.pending_versions is not None:
        # Keep the actual write order across files in a shell chain. SQL
        # applies both limits after temporary file ids have been resolved.
        mirror.pending_versions.append({"node_id": int(node_id), **entry})
        return
    entries = mirror.file_history.setdefault(int(node_id), [])
    entries.append(entry)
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


def file_versions(mirror, node, *, db=None, include_content: bool = True) -> list[dict[str, Any]]:
    """Newest first: the current version, then the remembered ones."""
    from iruka_vfs.mirror.durability import synchronous_writes

    current = str(node.content_text or "")
    versions: list[dict[str, Any]] = [
        {
            "version": int(node.version_no or 1), "current": True, "chars": len(current),
            **({"content": current} if include_content else {}),
        }
    ]
    if synchronous_writes():
        from iruka_vfs.mirror.durability import committed_versions

        versions.extend(committed_versions(db, mirror, node, include_content=include_content))
        return versions
    for entry in reversed(mirror.file_history.get(int(node.id), [])):
        versions.append(
            {
                "version": int(entry["version"]),
                "current": False,
                "chars": len(entry["content"]),
                "replaced_at": entry.get("replaced_at"),
                **({"content": entry["content"]} if include_content else {}),
            }
        )
    return versions


def serialize_file_history(mirror) -> str:
    live = {str(node_id): entries for node_id, entries in mirror.file_history.items() if entries and node_id in mirror.nodes}
    return json.dumps(live, ensure_ascii=False) if live else ""


def deserialize_file_history(raw_value: str | None, *, strict: bool = False) -> dict[int, list[dict[str, Any]]]:
    if raw_value is None:
        return {}
    try:
        payload = json.loads(raw_value)
        if not isinstance(payload, dict):
            raise ValueError("invalid history table")
        if strict:
            for node_id, entries in payload.items():
                if not isinstance(entries, list) or str(int(node_id)) != node_id or int(node_id) <= 0:
                    raise ValueError("invalid history row")
                previous = 0
                for item in entries:
                    if (
                        not isinstance(item, dict)
                        or type(item.get("version")) is not int
                        or item["version"] <= previous
                        or not isinstance(item.get("content"), str)
                        or not isinstance(item.get("replaced_at"), str)
                    ):
                        raise ValueError("invalid history entry")
                    previous = item["version"]
        return {int(node_id): list(entries or []) for node_id, entries in payload.items()}
    except (TypeError, ValueError, RecursionError) as exc:
        if strict:
            from iruka_vfs.errors import IncompleteWorkspaceSnapshot

            raise IncompleteWorkspaceSnapshot(
                "cannot upgrade damaged Redis file history, restore a consistent backup before retrying"
            ) from exc
        return {}


__all__ = [
    "deserialize_file_history",
    "drop_file_history",
    "file_versions",
    "record_file_version",
    "remap_file_history",
    "serialize_file_history",
]
