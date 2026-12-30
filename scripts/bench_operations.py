"""Time the common workspace operations and print the median and p95 of each.

Needs no database: files live in the in-memory repositories, and the workspace state is
kept either in this process (``--store local``) or in Redis (``--store redis``), which is
where the cost of an operation depends on the size of the workspace.

    python scripts/bench_operations.py
    python scripts/bench_operations.py --store redis --redis-url redis://127.0.0.1:6379/0
    python scripts/bench_operations.py --store redis --files 1000 --guidance full --json

The Redis run writes under its own key namespace and closes the workspace at the end.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from iruka_vfs import build_workspace_seed, create_workspace  # noqa: E402
from iruka_vfs.dependencies import VFSDependencies, configure_vfs_dependencies  # noqa: E402
from iruka_vfs.sqlalchemy_models import (  # noqa: E402
    Base,
    VFSFileNode,
    VFSShellCommand,
    VFSShellSession,
    VFSWorkspace,
)


def _timed(action, repeats: int) -> dict[str, float]:
    samples = []
    for index in range(repeats):
        started = time.perf_counter()
        action(index)
        samples.append((time.perf_counter() - started) * 1000)
    samples.sort()
    return {
        "median_ms": round(statistics.median(samples), 3),
        "p95_ms": round(samples[math.ceil(len(samples) * 0.95) - 1], 3),
    }


def run(store: str, redis_url: str, files: int, guidance: str, repeats: int) -> dict[str, object]:
    namespace = f"vfs-bench-{uuid.uuid4().hex[:8]}"
    configure_vfs_dependencies(
        VFSDependencies(
            settings=SimpleNamespace(
                default_tenant_id="bench",
                redis_key_namespace=namespace,
                redis_url=redis_url,
                database_url="sqlite://",
            ),
            AgentWorkspace=VFSWorkspace,
            VirtualFileNode=VFSFileNode,
            VirtualShellCommand=VFSShellCommand,
            VirtualShellSession=VFSShellSession,
            load_project_state_payload=lambda *args, **kwargs: {},
            runtime_profile="ephemeral-redis" if store == "redis" else "ephemeral-local",
        )
    )
    engine = create_engine(
        "sqlite+pysqlite://",
        future=True,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, class_=Session)

    seed_files = {
        f"/workspace/docs/f{index:04d}.md": f"line of text number {index}\n" * 80 for index in range(files)
    }
    seed_files["/workspace/big.md"] = "".join(
        f"paragraph {index} lorem ipsum dolor sit amet\n" for index in range(2500)
    )
    total_bytes = sum(len(content.encode()) for content in seed_files.values())
    row = VFSWorkspace(id=1, tenant_id="bench", runtime_key="bench", metadata_json={})
    workspace = create_workspace(
        workspace=row,
        tenant_id="bench",
        workspace_seed=build_workspace_seed(runtime_key="bench", tenant_id="bench", workspace_files=seed_files),
    )

    def ok(result: dict) -> None:
        if result["exit_code"] != 0:
            raise RuntimeError(result["stderr"])

    def read_directory(_index: int) -> None:
        if len(workspace.read_directory(db, "/workspace/docs")) != files:
            raise RuntimeError("directory read omitted files")

    results: dict[str, dict[str, float]] = {}
    with session_factory() as db:
        started = time.perf_counter()
        workspace.ensure(db, include_tree=False)
        results["bootstrap"] = {"median_ms": round((time.perf_counter() - started) * 1000, 1)}
        results["host_read_directory"] = _timed(read_directory, max(repeats // 4, 1))
        with workspace.agent_session(db, guidance=guidance) as shell:
            results["cat_small_file"] = _timed(
                lambda i: ok(shell.run(f"cat /workspace/docs/f{i % files:04d}.md")), repeats
            )
            results["append_small_file"] = _timed(
                lambda i: ok(shell.run(f"echo line{i} >> /workspace/docs/f{i % files:04d}.md")), repeats
            )
            results["edit_100kb_file"] = _timed(
                lambda i: ok(shell.run(f"edit /workspace/big.md --find 'paragraph {i} ' --replace 'PARA {i} '")),
                max(repeats // 2, 1),
            )
            results["grep_tree"] = _timed(
                lambda i: ok(shell.run(f"grep -l 'number {min(77, files - 1)}' /workspace/docs")), max(repeats // 4, 1)
            )
            results["host_append_during_agent_turn"] = _timed(
                lambda i: workspace.append(db, "/workspace/meeting/transcript.md", f"[{i}] speaker: words\n"),
                repeats,
            )
        results["host_write_new_file"] = _timed(
            lambda i: workspace.write(db, f"/workspace/out/n{i}.md", "hello " * 50), max(repeats // 2, 1)
        )
        results["run_and_save"] = _timed(
            lambda i: ok(workspace.run(db, "cat /workspace/docs/f0001.md", guidance=guidance)),
            max(repeats // 2, 1),
        )
        # Like bootstrap, removing the seeded tree is measured once. Exclude
        # persistence and the subsequent correctness check from this timing.
        started = time.perf_counter()
        ok(workspace.bash(db, "rm -r /workspace/docs", guidance=guidance))
        results["remove_tree"] = {"median_ms": round((time.perf_counter() - started) * 1000, 3)}
        if not workspace.flush() or any(path.startswith("/workspace/docs/") for path in workspace.read_directory(db, ".")):
            raise RuntimeError("recursive deletion did not persist")
        workspace.close(db)
    if store == "redis":
        import redis

        client = redis.Redis.from_url(redis_url)
        leftovers = list(client.scan_iter(match=f"{namespace}:*"))
        if leftovers:
            client.delete(*leftovers)
    return {
        "store": store,
        "guidance": guidance,
        "files": len(seed_files),
        "workspace_bytes": total_bytes,
        "operations": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--store", choices=["local", "redis"], default="local")
    parser.add_argument(
        "--redis-url", default=os.getenv("VFS_BENCH_REDIS_URL", "redis://127.0.0.1:6379/0")
    )
    parser.add_argument("--files", type=int, default=200, help="seed files of about 2 KB each (default 200)")
    parser.add_argument("--guidance", choices=["compact", "full"], default="compact")
    parser.add_argument("--repeats", type=int, default=200)
    parser.add_argument("--json", action="store_true", help="print one JSON object instead of a table")
    args = parser.parse_args()

    report = run(args.store, args.redis_url, max(args.files, 2), args.guidance, max(args.repeats, 4))
    if args.json:
        print(json.dumps(report))
        return
    print(
        f"store={report['store']} guidance={report['guidance']} files={report['files']} "
        f"size={report['workspace_bytes'] / 1024:.0f} KB"
    )
    print(f"{'operation':<32}{'median ms':>12}{'p95 ms':>12}")
    for name, numbers in report["operations"].items():
        p95 = numbers.get("p95_ms")
        print(f"{name:<32}{numbers['median_ms']:>12}{p95 if p95 is not None else '':>12}")


if __name__ == "__main__":
    main()
