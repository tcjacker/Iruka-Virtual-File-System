"""Measure one wide directory, repeated point operations and a move of a small subtree.

    python scripts/bench_large_workspace.py --files 10000
    python scripts/bench_large_workspace.py --files 100000 --repeats 10
    python scripts/bench_large_workspace.py --files 10000 --store redis --repeats 5
    python scripts/bench_large_workspace.py --store redis --repository sqlite --durability sync

Use VFS_BENCH_REDIS_URL for Redis. The optional SQLite file and Redis
namespace are temporary. The background checkpoint worker and async log queue
are disabled. SQL + Redis timings include durable command logging.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import tempfile
import time
import uuid
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine, event  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from iruka_vfs import (  # noqa: E402
    build_profile_dependencies, build_workspace_seed, configure_vfs_dependencies, constants, create_workspace, runtime_state,
)
from iruka_vfs.sqlalchemy_models import Base, VFSWorkspace  # noqa: E402
from iruka_vfs.integrations.agent import shell  # noqa: E402
from iruka_vfs.mirror import shards  # noqa: E402
from iruka_vfs.mirror.context import workspace_scope_for_db  # noqa: E402
from iruka_vfs.service_ops.state import get_redis_client, workspace_state_uses_redis  # noqa: E402
from iruka_vfs.workspace_state_store import RedisWorkspaceStateStore  # noqa: E402
from scripts.bench_operations import _timed  # noqa: E402
from tests.support import enforce_foreign_keys, without_background_checkpoints  # noqa: E402


def _legacy_bucket(field, rows):
    """Write the previous on-wire format to exercise its normal compatibility reader."""
    return field, json.dumps(rows, ensure_ascii=False, separators=(",", ":"))


def measure(workspace, db, files: int, repeats: int, *, bulk: bool):
    leaf = f"wide/f{files - 1:06d}"
    operations = {}

    def command(raw_cmd):
        result = workspace.bash(db, raw_cmd, guidance="compact")
        if result["exit_code"]:
            raise RuntimeError(result["stderr"])
        return result["stdout"]

    def read(_index):
        if command(f"cat {leaf}") != "before":
            raise RuntimeError("wrong contents for the last file in the directory")

    def rename(index):
        old, new = ("branch", "moved") if index % 2 == 0 else ("moved", "branch")
        command(f"mv {old} {new}")

    bootstrap = workspace.bootstrap_snapshot if bulk else workspace.ensure
    started = time.perf_counter()
    bootstrap(db, include_tree=False)
    operations["bootstrap_ms"] = round((time.perf_counter() - started) * 1000, 3)
    if workspace_state_uses_redis():
        # No process-local fields from bootstrap. Time the Redis snapshot
        # separately from shell parsing, SQL verification and lock acquisition.
        scope = workspace_scope_for_db(db)

        def cold_snapshot(_index):
            cold = RedisWorkspaceStateStore(redis_client_factory=get_redis_client)
            snapshot = cold.get_workspace_mirror(workspace.workspace_id, tenant_key="bench", scope_key=scope)
            if snapshot.nodes[snapshot.path_to_id[f"/workspace/{leaf}"]].content_text != "before":
                raise RuntimeError("cold snapshot did not match the seed")

        def cold_read(_index):
            cold = RedisWorkspaceStateStore(redis_client_factory=get_redis_client)
            with patch.object(runtime_state, "workspace_state_store", cold):
                if workspace.read_file(db, leaf) != "before":
                    raise RuntimeError("cold host read did not match the seed")

        operations["cold_snapshot"] = _timed(cold_snapshot, repeats)
        operations["cold_snapshot_ms"] = operations["cold_snapshot"]["median_ms"]
        operations["cold_read_file"] = _timed(cold_read, repeats)
    read(0)  # warm up the shell
    operations["cat_last"] = _timed(read, repeats)
    operations["append_last"] = _timed(lambda _: workspace.append(db, leaf, "文"), repeats)
    operations["create_sibling"] = _timed(lambda i: workspace.write(db, f"wide/n{i:06d}", "new"), repeats)
    operations["rename_subtree"] = _timed(rename, repeats)
    started = time.perf_counter()
    if not workspace.flush(db):
        raise RuntimeError("could not save the benchmark workspace")
    operations["flush_ms"] = round((time.perf_counter() - started) * 1000, 3)
    # Rebuild from the repository to catch lost or incorrectly remapped nodes.
    workspace.refresh(db, include_tree=False)
    branch = "moved" if repeats % 2 else "branch"
    if workspace.read_file(db, f"{branch}/sub/file") != "retained":
        raise RuntimeError("moved subtree was lost")
    if workspace.read_file(db, leaf) != "before" + "文" * repeats:
        raise RuntimeError("appended content was lost")
    if workspace.read_file(db, f"wide/n{repeats - 1:06d}") != "new":
        raise RuntimeError("new file was lost")
    return operations


def measure_backlog(workspace, db, count, size, namespace, redis_url):
    """Time distinct writes, then discard this benchmark's Redis data and verify SQL recovery."""
    import redis

    workspace.ensure(db, include_tree=False)
    parameter_bytes = 0

    def measure_statement(_connection, _cursor, sql, parameters, _context, many):
        nonlocal parameter_bytes
        if "virtual_background_" in sql and sql.startswith(("INSERT", "UPDATE")):
            for row in parameters if many else (parameters,):
                parameter_bytes += sum(len(v.encode()) for v in row if isinstance(v, str))

    body = "x" * size
    samples = []
    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", measure_statement)
    try:
        for index in range(count):
            start = time.perf_counter()
            workspace.write(db, f"file{index}", body)
            samples.append((time.perf_counter() - start) * 1000)
    finally:
        event.remove(engine, "before_cursor_execute", measure_statement)
    with redis.Redis.from_url(redis_url) as client:
        keys = list(client.scan_iter(match=f"{namespace}:*"))
        if not keys:
            raise RuntimeError("benchmark Redis namespace missing")
        client.delete(*keys)
    start = time.perf_counter()
    if not workspace.flush(db):
        raise RuntimeError("SQL recovery failed")
    recovery_ms = (time.perf_counter() - start) * 1000
    workspace.refresh(db, include_tree=False)
    contents = workspace.read_directory(db, ".")
    if contents != {f"/workspace/file{i}": body for i in range(count)}:
        raise RuntimeError("backlog did not survive cache loss")
    return dict(first_50_median_ms=statistics.median(samples[:50]),
                last_50_median_ms=statistics.median(samples[-50:]),
                recovery_parameter_bytes=parameter_bytes, recovery_and_flush_ms=recovery_ms)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--store", choices=["local", "redis"], default="local")
    parser.add_argument("--repository", choices=["memory", "sqlite"], default="memory")
    parser.add_argument("--durability", choices=["background", "sync"], default="background")
    parser.add_argument("--files", type=int, default=10000, help="files in the wide directory")
    parser.add_argument("--repeats", type=int, default=20)
    parser.add_argument("--ensure", action="store_true", help="use ensure instead of bulk bootstrap")
    parser.add_argument("--legacy-shards", action="store_true", help="benchmark the original plain JSON shard format")
    parser.add_argument("--backlog-bytes", type=int, default=0,
                        help="write --files pending files of this size, then verify recovery after Redis loss")
    args = parser.parse_args()
    if args.backlog_bytes and (args.backlog_bytes < 0 or args.durability != "background"
                               or args.repository != "sqlite" or args.store != "redis"):
        parser.error("backlog requires a positive size, background, SQLite and Redis")
    if args.files < 1 or args.repeats < 1:
        parser.error("files and repeats must be positive")
    if args.durability == "sync" and (args.repository != "sqlite" or args.store != "redis"):
        parser.error("sync requires --repository sqlite --store redis")
    if args.legacy_shards and (args.store != "redis" or not 0 < constants.VFS_REDIS_SHARD_MIN_NODES <= args.files):
        parser.error("--legacy-shards requires Redis and a file count at or above the enabled sharding threshold")
    with tempfile.TemporaryDirectory(prefix="iruka-bench-") as folder:
        run(args, Path(folder))


def run(args, folder: Path) -> None:
    namespace = f"iruka-scale-{uuid.uuid4().hex}"
    persistent = args.repository == "sqlite"
    url = f"sqlite+pysqlite:///{folder / 'benchmark.db'}" if persistent else "sqlite://"
    settings = SimpleNamespace(
        default_tenant_id="bench", redis_key_namespace=namespace, database_url=url,
        redis_url=os.getenv("VFS_BENCH_REDIS_URL", "redis://127.0.0.1:6379/0"),
    )
    configure_vfs_dependencies(build_profile_dependencies(
        settings=settings, runtime_profile="persistent" if persistent else f"ephemeral-{args.store}",
        repository_backend="sqlalchemy" if persistent else "memory",
        workspace_state_backend="redis" if args.store == "redis" else "local-memory",
        durability=args.durability,
    ))
    if persistent:
        engine = create_engine(url)
        enforce_foreign_keys(engine)
        with engine.connect() as conn:
            conn.exec_driver_sql("PRAGMA journal_mode=WAL")
    else:
        engine = create_engine(url, poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    files = {f"wide/f{i:06d}": "before" for i in range(args.files)}
    files["branch/sub/file"] = "retained"
    if args.backlog_bytes:
        files = {}
    workspace = create_workspace(
        workspace=VFSWorkspace(id=1, tenant_id="bench", runtime_key="bench", metadata_json={}),
        workspace_seed=build_workspace_seed(runtime_key="bench", tenant_id="bench", workspace_files=files),
    )
    capacity = args.files + args.repeats + 10
    try:
        with (
            session_factory() as db,
            patch.object(constants, "VFS_MAX_WORKSPACE_NODES", capacity),
            patch.object(shell, "ensure_async_log_worker", lambda *a, **kw: None),
            patch.object(shell, "enqueue_virtual_command_log", lambda *a, **kw: None),
            patch.object(shell, "ASYNC_COMMAND_LOGGING", True),
            patch.object(shards, "_encode_bucket", _legacy_bucket) if args.legacy_shards else nullcontext(),
            without_background_checkpoints(session_factory),
        ):
            if persistent:
                db.add(workspace.workspace)
                db.commit()
            try:
                if args.backlog_bytes:
                    timings = measure_backlog(workspace, db, args.files, args.backlog_bytes, namespace, settings.redis_url)
                else:
                    timings = measure(workspace, db, args.files, args.repeats, bulk=not args.ensure)
                print(json.dumps({**vars(args), "operations": timings}, indent=2))
            finally:
                workspace.close(db)
    finally:
        engine.dispose()
        if args.store == "redis":
            import redis

            with redis.Redis.from_url(settings.redis_url) as client:
                keys = list(client.scan_iter(match=f"{namespace}:*"))
                if keys:
                    client.delete(*keys)


if __name__ == "__main__":
    main()
