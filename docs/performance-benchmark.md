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

- The virtual shell runs with the in-process store. Redis adds the time to read and decode the workspace on every command: measure that with `python scripts/bench_operations.py --store redis --redis-url …`.
- Nothing is written to a real database: the `flush` numbers are for the in-memory repositories. `scripts/run_pg_benchmark.py` measures PostgreSQL.
- The files on the computer are in the operating system's cache. A cold disk is slower.
- Compare reports from the same computer only.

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
