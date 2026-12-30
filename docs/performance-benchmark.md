# Performance benchmark

[中文](performance-benchmark.zh-CN.md)

`benchmarks/performance` answers two questions: how fast is the virtual shell, and how does it differ from a real shell on the same commands. It calls no model and needs no Redis or database server. It is not part of the installed package.

```bash
python -m benchmarks.performance                         # everything, about half a minute
python -m benchmarks.performance --parts speed,parity    # some parts
python -m benchmarks.performance --sizes 100,1000,5000   # other workspace sizes
python -m benchmarks.performance --no-local              # run nothing on the computer
```

Other options: `--documents N` (files in the speed part, default 500), `--repeats N` (default 30), `--threads 1,4,8`, `--guidance full|compact`, `--out DIR` (default `benchmark_reports/`, ignored by git). Each run writes a JSON and a Markdown report.

## The parts

| Part | What it measures |
|---|---|
| `speed` | 18 commands (reading, searching, pipelines, writing, copying, a chain), median and p95, in the virtual shell and in bash |
| `scaling` | Some of them, and the host calls (`ensure`, `read_file`, `write`, `append`, `flush`, `run`), for each number of documents |
| `concurrency` | Commands per second with several threads, on one shared workspace and on a workspace each. Commands that failed are counted |
| `parity` | 77 commands run once on each side, on fresh files; compares exit code, output and the files afterwards |

## Reading the speed numbers

The computer is measured in two ways. *New bash* starts `bash -c` for every command, as the shell tool of a coding agent does. *Open bash* keeps one shell running, which leaves out the start of the shell but not of the programs it calls. The virtual shell starts no process, so it wins on small commands; a pipeline over a large file is work done in Python and can be slower than the real tools.

- The virtual shell runs with the in-process store. Measure Redis overhead with `python scripts/bench_operations.py --store redis --redis-url …`. Large sharded mirrors can reuse unchanged buckets across commands.
- Nothing is written to a real database: the `flush` numbers are for the in-memory repositories. `scripts/run_pg_benchmark.py` measures PostgreSQL.
- The files on the computer are in the operating system's cache. A cold disk is slower.
- Compare reports from the same computer only.

## Large directories

```bash
python scripts/bench_large_workspace.py --files 100000 --repeats 10
export VFS_BENCH_REDIS_URL=redis://localhost:6379/0
VFS_REDIS_SHARD_MIN_NODES=0 python scripts/bench_large_workspace.py --store redis --files 100000 --repeats 7
python scripts/bench_large_workspace.py --store redis --files 100000 --repeats 7
VFS_REDIS_SHARD_MIN_NODES=0 python scripts/bench_large_workspace.py --store redis --files 100000 --repeats 7 --repository sqlite --durability sync
python scripts/bench_large_workspace.py --store redis --files 100000 --repeats 7 --repository sqlite --durability sync --legacy-shards
python scripts/bench_large_workspace.py --store redis --files 100000 --repeats 7 --repository sqlite --durability sync
python scripts/bench_large_workspace.py --store redis --files 100000 --repeats 7 --repository sqlite --durability background
```

The script reads and appends to the last file in a wide directory, creates siblings and renames a small adjacent subtree. It reports medians and p95 for repeated operations, times bootstrap and the final flush separately, then verifies the changes after a refresh. Use `--ensure` for regular initialization. The default is bulk bootstrap.

The first two Redis runs use an in-memory repository to compare sharding off and on. Each has its own namespace. Each cold sample starts with an empty process cache. `cold_snapshot` measures fetching the Redis snapshot and resolving its last file. `cold_snapshot_ms` reports that median. `cold_read_file` measures the public host call including SQL validation in both persistent modes. Both reuse connections and an existing Redis snapshot. Process launch, a SQL rebuild after Redis loss and cold disk I/O fall outside these measurements. Other repeated operations follow a warm-up. All runs use compact shell output, disable the async log queue and automatic checkpoints, and raise the node limit for the benchmark process only.

The final four runs use a temporary SQLite file with foreign keys and WAL. The first three SQLite runs compare sharding off, plain JSON shards (`--legacy-shards`) and the current lazy decoder with identical history, agent and journal persistence. In synchronous mode each write includes SQL commit and Redis publication. Here `flush_ms` measures only the final check for pending changes. The last run measures foreground recovery records in background mode and times the final checkpoint separately. Both modes include SQL command logging in shell timings. Compare the same file count on the same hardware. Remote PostgreSQL latency needs a separate measurement.

### Background write backlog

```bash
python scripts/bench_large_workspace.py --store redis --repository sqlite --files 350 --backlog-bytes 8192
```

With the worker paused, create distinct files and compare median latency over the first and last 50 writes. The byte count sums string parameters of recovery table INSERT and UPDATE statements. Physical disk traffic will differ. The script then deletes its own Redis namespace, times recovery and flush, and verifies every file.

## Reading the parity results

| Result | Meaning |
|---|---|
| `same` | Same output, exit code and files |
| `final_newline`, `spacing`, `order` | The same text but for that |
| `paths` | Full paths where the real command repeats the path as it was typed |
| `message` | Same effect; the virtual shell reports it in a line where the real command is silent |
| `output`, `exit_code`, `files` | Other text, another failure code, other files afterwards |
| `vfs_fails`, `local_fails` | Only that side exited non-zero |
| `not_installed` | The program is missing on the computer (often `rg`), so nothing was compared |

A case whose difference is intended says why in its `by_design` field, and the report lists it apart. What is left under "Different otherwise" is the list to look at. The computer's own tools vary: macOS has the BSD versions, Linux the GNU ones, so the same commit can give slightly different results.

## Safety and adding cases

The commands for the computer come only from `benchmarks/performance/cases.py`, and run in a temporary directory that is removed afterwards. Do not feed it commands from model reports: they would run for real, with your permissions. Use relative paths, so the text is the same on both sides.

`tests/test_performance_benchmark.py` runs every case once and asserts no times.
