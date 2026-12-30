"""Versioned Redis fields for large mirrors.

The metadata lists every live hash field. A field name includes a fresh
publication id and is never reused for different data. Readers verify this
list even on a cache hit. Writers replace changed fields and publish the list
in the same Redis transaction, so no old generations need garbage collection.
New buckets carry a row count and checksum in the name. A cold reader can
verify the entire snapshot up front and parse only the buckets it touches.
"""
from __future__ import annotations

import base64
import json
import threading
import zlib
from collections import OrderedDict
from collections.abc import MutableMapping
from dataclasses import dataclass
from uuid import uuid4

from iruka_vfs import constants
from iruka_vfs.errors import IncompleteWorkspaceSnapshot
from iruka_vfs.limits import _utf8_size
from iruka_vfs.workspace_state_serialization import _decode_node, _serialize_node_payload, _virtual_file_node_model


# Changing the routing function requires a new format version. Each table
# (nodes, paths, children) has at most 128 buckets, even for sparse SQL ids.
_TABLES = ("n", "p", "c")
_BUCKETS = {f"{kind}{i}" for kind in _TABLES for i in range(128)} | {"v", "seed"}
_MIN_PACKED_BYTES = 8192
_MAX_PACKED_BYTES = 256 * 1024


def _bucket(kind, key):
    number = zlib.crc32(key.encode("utf-8")) if kind == "p" else (key or 0)
    return f"{kind}{number % 128}"


def _encode_value(kind, value):
    if kind == "n":
        return _serialize_node_payload(value)
    if kind == "c":
        return list(value)  # detach from a directory that the writer can still edit
    return value


def _decode_field(field, raw):
    try:
        rows = json.loads(raw)
        if field.startswith("seed:"):
            if not isinstance(rows, list) or not all(isinstance(path, str) for path in rows):
                raise ValueError("invalid seed paths")
            return rows
        if not isinstance(rows, dict) or not rows:
            raise ValueError("invalid bucket")
        if field.startswith("p"):
            return rows
        return {None if key == "null" else int(key): value for key, value in rows.items()}
    except (ValueError, TypeError, RecursionError) as exc:
        raise IncompleteWorkspaceSnapshot("invalid Redis mirror shard") from exc


def _checksum(prefix: str, raw: str) -> str:
    return f"{zlib.crc32(raw.encode('utf-8'), zlib.crc32(prefix.encode('utf-8'))):08x}"


def _encode_bucket(field, rows):
    """Return a versioned field and a text value for decode_responses=True."""
    text = json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
    # Compress repetitive node/path buckets only. Very large file writes
    # and frequent edits to wide child arrays must not pay a deflate pass.
    if field[0] in "np" and len(text) <= _MAX_PACKED_BYTES:
        raw = text.encode("utf-8")
        if _MIN_PACKED_BYTES <= len(raw) <= _MAX_PACKED_BYTES:
            packed = zlib.compress(raw, level=1)
            if 2 * len(packed) < len(raw):
                text = f"z:{len(raw)}:" + base64.b64encode(packed).decode("ascii")
    prefix = f"{field}:{len(rows)}"
    return f"{prefix}:{_checksum(prefix, text)}", text


def _expanded_size(raw):
    if not raw.startswith("z:"):
        return _utf8_size(raw)
    end = raw.find(":", 2, 9)  # z:<up to six decimal digits>:<base64>
    if end < 0 or not raw[2:end].isdecimal():
        raise IncompleteWorkspaceSnapshot("invalid Redis mirror shard payload size")
    length = int(raw[2:end])
    if not len(raw) <= length <= _MAX_PACKED_BYTES:
        raise IncompleteWorkspaceSnapshot("invalid Redis mirror shard payload size")
    return length


def _inflate(raw):
    try:
        expected = _expanded_size(raw)
        # Limit the output during decompression, including on a forged length.
        stream = zlib.decompressobj()
        data = stream.decompress(base64.b64decode(raw.split(":", 2)[2], validate=True), expected + 1)
        if len(data) != expected or not stream.eof or stream.unused_data:
            raise ValueError("invalid compressed bucket")
        return data
    except (ValueError, zlib.error) as exc:
        raise IncompleteWorkspaceSnapshot("invalid compressed Redis mirror shard") from exc


class _PackedBucket:
    """Hold immutable data obtained by the snapshot transaction until first use.

    Fetching a field later by name would race a concurrent edit or expiry. The
    cache and any number of readers can share this object, even after eviction.
    """

    __slots__ = ("_count", "_field", "_lock", "_raw", "_rows")

    def __init__(self, field: str, raw: str):
        prefix, _, checksum = field.rpartition(":")
        count = prefix.rpartition(":")[2]
        if len(count) > 12 or not count.isdecimal() or not 0 < int(count) <= _expanded_size(raw):
            raise IncompleteWorkspaceSnapshot("invalid Redis mirror shard row count")
        if _checksum(prefix, raw) != checksum:
            raise IncompleteWorkspaceSnapshot("invalid Redis mirror shard size or checksum")
        self._field = field
        self._count = int(count)
        self._raw = raw
        self._rows = None
        self._lock = threading.Lock()

    def __len__(self):
        return self._count

    def unpack(self):
        if self._rows is None:
            with self._lock:
                if self._rows is None:
                    raw = self._raw
                    rows = _decode_field(self._field, _inflate(raw) if raw.startswith("z:") else raw)
                    if len(rows) != self._count:
                        raise IncompleteWorkspaceSnapshot("invalid Redis mirror shard row count")
                    self._rows = rows
                    self._raw = None
        return self._rows


def _unpack(chunk):
    return chunk.unpack() if isinstance(chunk, _PackedBucket) else chunk


def _load_bucket(field, raw):
    # The original bucket:generation names have no trustworthy row counts.
    if field.count(":") == 1:
        return _decode_field(field, raw)
    if field.count(":") != 3:
        raise IncompleteWorkspaceSnapshot("invalid Redis mirror shard field")
    chunk = _PackedBucket(field, raw)
    return chunk.unpack() if field.startswith("seed:") else chunk


@dataclass(frozen=True)
class _Snapshot:
    key: str
    versions: dict[str, str]
    chunks: dict[str, dict | list[str] | _PackedBucket]


class ShardMap(MutableMapping):
    """Copy on access for mutable values, isolated to one WorkspaceMirror."""

    def __init__(self, snapshot, kind, tenant):
        self.snapshot = snapshot
        self.kind = kind
        self._tenant = tenant
        self._live = {}
        self._deleted = set()
        self._size = sum(len(rows) for field, rows in snapshot.chunks.items() if field.startswith(kind))

    def _base(self, key):
        return _unpack(self.snapshot.chunks.get(_bucket(self.kind, key), {}))

    def __getitem__(self, key):
        if key in self._live:
            return self._live[key]
        if key in self._deleted:
            raise KeyError(key)
        raw = self._base(key)[key]
        if self.kind == "p":
            return raw
        value = list(raw) if self.kind == "c" else _decode_node(_virtual_file_node_model(), raw, self._tenant)
        self._live[key] = value
        return value

    def __contains__(self, key):
        return key in self._live or (key not in self._deleted and key in self._base(key))

    def __setitem__(self, key, value):
        if key not in self:
            self._size += 1
        self._deleted.discard(key)
        self._live[key] = value

    def __delitem__(self, key):
        if key not in self:
            raise KeyError(key)
        self._live.pop(key, None)
        self._deleted.add(key)
        self._size -= 1

    def __len__(self):
        return self._size

    def __iter__(self):
        for field, rows in self.snapshot.chunks.items():
            if field.startswith(self.kind):
                for key in _unpack(rows):
                    if key not in self._deleted:
                        yield key
        for key in self._live:
            if key not in self._base(key):
                yield key

    def changes(self):
        # Looking up a node or directory does not itself require a rewrite.
        # Also catch edits whose dirty ids were cleared by a SQL confirmation.
        for key in self._deleted:
            yield key, None
        for key, value in self._live.items():
            raw = _encode_value(self.kind, value)
            if raw != self._base(key).get(key):
                yield key, raw

    def payloads(self):
        """Full node export for refresh and backwards-compatible snapshots."""
        rows = {
            str(key): raw
            for field, chunk in self.snapshot.chunks.items() if field.startswith("n")
            for key, raw in _unpack(chunk).items() if key not in self._deleted
        }
        rows.update((str(key), _serialize_node_payload(value)) for key, value in self._live.items())
        return rows

    def rebase(self, snapshot):
        # The caller may still hold references into _live in the same command.
        self.snapshot = snapshot
        self._deleted.clear()


class ShardCache:
    """LRU of private fields, charged by uncompressed UTF-8 size."""

    def __init__(self):
        self._lock = threading.Lock()
        self._cache = OrderedDict()
        self._bytes = 0

    def _remember(self, key, field, rows, raw):
        limit = constants.VFS_REDIS_SHARD_CACHE_BYTES
        if limit <= 0:
            return
        size = _expanded_size(raw)
        if size > limit:
            return
        with self._lock:
            token = (key, field)
            if token in self._cache:
                return
            self._cache[token] = (rows, size)
            self._bytes += size
            self._trim()

    def _trim(self):
        limit = max(constants.VFS_REDIS_SHARD_CACHE_BYTES, 0)
        while self._bytes > limit:
            _, (_, removed) = self._cache.popitem(last=False)
            self._bytes -= removed

    def forget(self, key):
        with self._lock:
            for token in [item for item in self._cache if item[0] == key]:
                _, size = self._cache.pop(token)
                self._bytes -= size

    def peek_metadata(self, client, key, payload):
        """Keep the bootstrap path list out of every metadata read and write."""
        metadata = dict(payload.get("workspace_metadata") or {})
        fields = payload.get("shards_v1")
        if not isinstance(fields, list):
            return metadata
        field = next((name for name in fields if isinstance(name, str) and name.startswith("seed:")), None)
        if field is None:
            return metadata
        with self._lock:
            self._trim()
            entry = self._cache.get((key, field))
        if entry is not None:
            paths = entry[0]
        else:
            raw = client.hget(key, field)
            if raw is None:
                # Metadata can outlive this version. A full load verifies
                # the manifest and can recover the mirror from its repository.
                return metadata
            try:
                paths = _load_bucket(field, raw)
            except IncompleteWorkspaceSnapshot:
                return metadata
            self._remember(key, field, paths, raw)
        metadata["virtual_workspace_files"] = list(paths)
        return metadata

    def read(self, client, key, payload, *, all_fields=None):
        """Return None on a generation change. Caller can retry atomically."""
        fields = payload["shards_v1"]
        if not isinstance(fields, list) or not all(isinstance(name, str) for name in fields):
            raise IncompleteWorkspaceSnapshot("invalid Redis mirror shard manifest")
        versions = {name.split(":", 1)[0]: name for name in fields}
        if not fields or len(versions) != len(fields) or not _BUCKETS.issuperset(versions):
            raise IncompleteWorkspaceSnapshot("invalid Redis mirror shard manifest")
        chunks = {}
        missing = []
        with self._lock:
            self._trim()
            for bucket, field in versions.items():
                if bucket == "v":  # generation marker, the field name is enough
                    continue
                token = (key, field)
                entry = self._cache.get(token)
                if entry is None:
                    missing.append(field)
                else:
                    self._cache.move_to_end(token)
                    chunks[bucket] = entry[0]
        if all_fields is None:
            # HKEYS and HMGET see one state, including on a concurrent rename
            # replacing exactly as many fields as it removed.
            pipe = client.pipeline(transaction=True)
            pipe.hkeys(key)
            if missing:
                pipe.hmget(key, missing)
            found, *values = pipe.execute()
            if set(found) != set(fields):
                return None
            fetched = zip(missing, values[0] if missing else (), strict=True)
        else:
            if set(all_fields) != set(fields):
                raise IncompleteWorkspaceSnapshot("incomplete Redis mirror: missing or inconsistent shards")
            fetched = ((field, all_fields[field]) for field in missing)
        for field, raw in fetched:
            if raw is None:
                raise IncompleteWorkspaceSnapshot("incomplete Redis mirror: missing shard")
            rows = _load_bucket(field, raw)
            chunks[field.split(":", 1)[0]] = rows
            self._remember(key, field, rows, raw)
        snapshot = _Snapshot(key, versions, chunks)
        if "seed" in chunks:
            payload["workspace_metadata"]["virtual_workspace_files"] = list(chunks["seed"])
        return tuple(ShardMap(snapshot, kind, payload["tenant_key"]) for kind in _TABLES)

    def published(self, plan, mirror):
        snapshot = plan.snapshot
        if plan.replaced is None:
            self.forget(snapshot.key)
        else:
            with self._lock:
                for field in plan.obsolete:
                    old = self._cache.pop((snapshot.key, field), None)
                    if old is not None:
                        self._bytes -= old[1]
        for field, raw in plan.writes.items():
            bucket = field.split(":", 1)[0]
            if bucket != "v":
                self._remember(snapshot.key, field, snapshot.chunks[bucket], raw)
        for mapping in (mirror.nodes, mirror.path_to_id, mirror.children_by_parent):
            if isinstance(mapping, ShardMap):
                mapping.rebase(snapshot)


@dataclass(frozen=True)
class ShardWrite:
    snapshot: _Snapshot
    replaced: dict[str, str] | None
    writes: dict[str, str]

    @property
    def obsolete(self):
        return set(self.replaced.values()) - set(self.snapshot.versions.values()) if self.replaced else set()

    def queue(self, writer):
        if self.replaced is None:
            writer.delete(self.snapshot.key)
        elif obsolete := self.obsolete:
            writer.hdel(self.snapshot.key, *obsolete)
        if self.writes:
            writer.hset(self.snapshot.key, mapping=self.writes)


def plan_write(client, key, mirror, *, force_full=False, metadata_only=False):
    """Make a detached candidate. Change the local snapshot only after EXEC."""
    from iruka_vfs.sqlalchemy_models import VFSFileNode

    tables = (mirror.nodes, mirror.path_to_id, mirror.children_by_parent)
    source = mirror.nodes.snapshot if isinstance(mirror.nodes, ShardMap) else None
    minimum = constants.VFS_REDIS_SHARD_MIN_NODES
    # A backlog may be large in bytes long before the directory is wide.
    # Switch once while it drains. Zero still disables sharding entirely.
    backlog = mirror.background_id and (
        source is not None or len(mirror.dirty_structure_node_ids) >= 128
        or ((mirror.content_bytes or 0) >= 256 * 1024 and (
            len(mirror.dirty_structure_node_ids) + len(mirror.dirty_content_node_ids) >= 16
        ))
    )
    if (
        minimum <= 0 or (len(mirror.nodes) < minimum and not backlog)
        or _virtual_file_node_model() is not VFSFileNode
        or not hasattr(client, "hset") or not hasattr(client, "pipeline")
    ):
        return None

    generation = base64.urlsafe_b64encode(uuid4().bytes).decode("ascii").rstrip("=")
    if (
        not force_full and source is not None and source.key == key
        and all(isinstance(table, ShardMap) and table.snapshot is source for table in tables)
    ):
        # Copy a bucket at most once, regardless of the number of edits in it.
        changed = {}
        for table in (() if metadata_only else tables):
            for item, raw in table.changes():
                bucket = _bucket(table.kind, item)
                if bucket not in changed:
                    changed[bucket] = _unpack(source.chunks.get(bucket, {})).copy()
                if raw is None:
                    changed[bucket].pop(item, None)
                else:
                    changed[bucket][item] = raw
        chunks = source.chunks.copy()
        versions = source.versions.copy()
        replaced = source.versions
    else:
        changed = {}
        for kind, table in zip(_TABLES, tables, strict=True):
            for item, value in table.items():
                changed.setdefault(_bucket(kind, item), {})[item] = _encode_value(kind, value)
        chunks, versions, replaced = {}, {}, None

    seed = mirror.workspace_metadata.get("virtual_workspace_files")
    if seed != chunks.get("seed"):
        valid = isinstance(seed, list) and all(isinstance(path, str) for path in seed)
        changed["seed"] = list(seed) if valid else []

    # A pure deletion can leave a strict subset of the old keys. A cwd
    # change may retain every single one. Still fence out previous writers.
    versions["v"] = f"v:{generation}"
    writes = {versions["v"]: "1"}
    for bucket, rows in changed.items():
        if rows:
            chunks[bucket] = rows
            field, raw = _encode_bucket(f"{bucket}:{generation}", rows)
            versions[bucket] = field
            writes[field] = raw
        else:
            chunks.pop(bucket, None)
            versions.pop(bucket, None)
    return ShardWrite(_Snapshot(key, versions, chunks), replaced, writes)
