# Repository Guidelines

## Project Structure & Module Organization

Core runtime code lives in [`iruka_vfs/`](/Users/tc/ai/Iruka-Virtual-File-System/iruka_vfs). The public surface is `iruka_vfs.create_workspace(...)` and the `VirtualWorkspace` handle in `iruka_vfs/sdk/`; `service.py` is an internal hub of re-exports that lower layers call through. See `CLAUDE.md` for the layers and `docs/architecture.md` for the module tree. Example usage is in [`examples/standalone_sqlite_demo.py`](/Users/tc/ai/Iruka-Virtual-File-System/examples/standalone_sqlite_demo.py). Schema and index SQL lives under [`sql/`](/Users/tc/ai/Iruka-Virtual-File-System/sql).

## Build, Test, and Development Commands

Set up a local environment with:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

Useful commands:

- `python3 examples/standalone_sqlite_demo.py`: runs the standalone SQLite demo end to end.
- `python3 -m compileall iruka_vfs examples/standalone_sqlite_demo.py`: quick syntax and import sanity check.
- `rg 'pattern' iruka_vfs docs examples`: preferred fast search across the repo.

## Coding Style & Naming Conventions

Target Python 3.11+ and use 4-space indentation. Follow existing module style: `snake_case` for files, functions, and variables; `PascalCase` for dataclasses and models; `UPPER_SNAKE_CASE` for constants. Prefer explicit absolute imports such as `from iruka_vfs.service import ...`. Keep modules narrowly scoped and avoid mixing runtime orchestration with persistence or parsing logic.

## Testing Guidelines

Tests live in `tests/` as `unittest.TestCase` classes run under pytest: `python -m pytest -q` (about 3 seconds, no Redis or database needed). For a behavioural change, run the suite and `python examples/standalone_sqlite_demo.py`. The PostgreSQL and Redis integration files are skipped unless `VFS_TEST_DATABASE_URL` / `VFS_TEST_REDIS_URL` are set; CI runs them against service containers.

## Commit & Pull Request Guidelines

Commit subjects use a type prefix: `feat:`, `fix:`, `docs:`, `test:`, `chore:`. Pull requests should include a concise summary, the reason for the change, and exact validation steps you ran. Include sample commands or output when changing public APIs, docs, or runtime behavior.

## Security & Configuration Tips

Do not commit secrets, local database URLs, or generated runtime artifacts. Keep host-specific adapters outside this package unless the change is truly runtime-generic. When documenting connection strings, use placeholders rather than real credentials.
