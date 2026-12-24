# Model benchmark

[中文](model-benchmark.zh-CN.md)

`benchmarks/agent_tasks` measures how well a model works in the virtual shell: 26 file tasks (14 small ones and 12 harder ones: whole directories, many files, text processing, line edits), each run in a fresh in-memory workspace (`ephemeral-local`, no Redis or database server). The model gets one tool, `bash`, and a three-sentence system prompt; everything else it learns from the runtime's own output, which is what the benchmark is about.

It is not part of the installed package.

## Run it

```bash
python -m benchmarks.agent_tasks --list                    # the tasks
python -m benchmarks.agent_tasks                           # reference run: no model, no key
python -m benchmarks.agent_tasks --provider anthropic --model <model-id>
python -m benchmarks.agent_tasks --provider openai --model <model-id>
python -m benchmarks.agent_tasks --provider openrouter --model <vendor/model>
python -m benchmarks.agent_tasks --provider deepseek --model <model-id>
python -m benchmarks.agent_tasks --provider openai-compatible --model <id> \
    --base-url https://host/v1 --api-key-env MY_KEY
```

| provider | how it calls the model | credentials |
|---|---|---|
| `reference` | replays each task's built-in solution | none |
| `anthropic` | the official SDK (`pip install anthropic`) | `ANTHROPIC_API_KEY`, or an `ant auth login` profile |
| `openai` | the `/responses` endpoint, standard library only (its reasoning models refuse tool calls on `/chat/completions`) | `OPENAI_API_KEY` |
| `openrouter`, `deepseek` | `/chat/completions` with tool calling, standard library only | `OPENROUTER_API_KEY`, `DEEPSEEK_API_KEY` |
| `openai-compatible` | the same protocol at `--base-url` | the variable named by `--api-key-env` |

Other options: `--suite` (which tasks, see [MCPMark](#mcpmark)), `--tasks a,b` (a subset), `--repeats N`, `--max-turns N` (default 30), `--effort` (Anthropic and OpenAI), `--out DIR` (default `benchmark_reports/`, which is git-ignored), and `--guidance full|compact`. With `full` the model sees the workspace outline, the read-back hint and, after a failed command, the path hint; with `compact` only exit code, stdout, stderr and cwd. Running both shows what the guidance is worth to a model.

A real run sends the task text and the command output to the provider and is billed by it. The workspaces contain only the made-up files in `tasks.py`, or with `--suite mcpmark` MCPMark's files.

## MCPMark

`--suite mcpmark` runs the 40 filesystem tasks of [MCPMark](https://github.com/eval-sys/mcpmark) (Apache-2.0) instead: 10 easy and 30 standard ones, about sorting out folders, reading many files, extracting data and finding code. `--suite mcpmark-easy` and `--suite mcpmark-standard` run one level. They are scored separately from this repository's own tasks (`--suite core`, the default).

```bash
python -m benchmarks.agent_tasks.mcpmark                   # once: downloads about 53 MB into benchmark_data/ (git-ignored)
python -m benchmarks.agent_tasks --suite mcpmark           # reference run
python -m benchmarks.agent_tasks --suite mcpmark-easy --provider openai --model <model-id>
```

Nothing of MCPMark is in this repository except the reference solutions, which contain the expected results. `mcpmark_manifest.json` pins the commit and the SHA-256 of every file; a file that differs is refused. The final workspace is written to a temporary directory and MCPMark's unchanged `verify.py` decides.

Its scores are not directly comparable with MCPMark's published ones:

- The model works through this shell, not through the filesystem MCP server, and one sentence in front of the task says where the test directory is.
- A workspace holds text only. A binary file (images, videos, `.DS_Store`) is replaced by text of the same size, at most 1 MB. No task needs the content.
- MCPMark's scripts check the result they ask for and mostly do not notice other changes. `passed` is therefore less strict than for the core tasks.
- The tasks and answers are public, so a model may have seen them in training.

## What is measured

| metric | meaning |
|---|---|
| passed | the final workspace (and, for question tasks, the final answer) is right, and nothing outside the task was changed |
| clean | passed, and no command failed on the way |
| failed commands, by kind | `path` (a file that is not there), `syntax` (a command, option or shell form the runtime does not have), `overwrite` (`>` onto an existing file), `edit_miss` (the text to replace is not in the file), `other`. A `grep`/`rg` that finds nothing exits 1 but is not counted |
| commands per passed run | next to the length of the reference solution |
| tokens, seconds | as reported by the provider |

Pass rate says whether a model can do the work. Clean rate and the failure kinds say how much it fights the runtime, which is the number to watch when the command set or the hints change.

A run that ends in a provider error (an HTTP failure, a refusal, a reply cut off) is counted as an error, not as a wrong answer. The Anthropic adapter sets no fallback model, so a refusal is not silently answered by another model.

## Keeping the tasks current

Each task carries a reference solution in today's command set. `tests/test_model_benchmark.py` runs all of them and fails when one no longer passes cleanly, or when a task's check would accept the untouched workspace. A change to the commands that breaks a task therefore breaks the suite, and the task is fixed in the same change.

The MCPMark references are run by `tests/test_mcpmark_benchmark.py`, which skips them when the data was not downloaded (as in CI).

To add a task, append a `Task` to `TASKS` in `benchmarks/agent_tasks/tasks.py`: the files, the instruction, a `check(files, answer, initial)` that returns the list of problems, and the reference commands. Use `_untouched` so that stray changes fail the task.
