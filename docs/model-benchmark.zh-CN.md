# 模型评测

[English](model-benchmark.md)

`benchmarks/agent_tasks` 用来衡量一个模型在虚拟 shell 里干活的表现：26 道文件任务（14 道小题，加 12 道更难的：整目录操作、批量文件、文本处理、按行编辑），每道题都在一个全新的内存 workspace 里运行（`ephemeral-local`，不需要 Redis 或数据库服务）。模型只有一个工具 `bash` 和三句话的系统提示，其余的都要从运行时自己的输出里学到，这正是这套评测要看的东西。

它不属于安装包的一部分。

## 运行

```bash
python -m benchmarks.agent_tasks --list                    # 列出题目
python -m benchmarks.agent_tasks                           # 参考运行：不调用模型，不需要密钥
python -m benchmarks.agent_tasks --provider anthropic --model <模型 id>
python -m benchmarks.agent_tasks --provider openai --model <模型 id>
python -m benchmarks.agent_tasks --provider openrouter --model <厂商/模型>
python -m benchmarks.agent_tasks --provider deepseek --model <模型 id>
python -m benchmarks.agent_tasks --provider openai-compatible --model <id> \
    --base-url https://host/v1 --api-key-env MY_KEY
```

| provider | 调用方式 | 凭据 |
|---|---|---|
| `reference` | 回放每道题自带的参考解法 | 不需要 |
| `anthropic` | 官方 SDK（`pip install anthropic`） | `ANTHROPIC_API_KEY`，或 `ant auth login` 的登录 |
| `openai` | `/responses` 接口，只用标准库（它的推理模型在 `/chat/completions` 上拒绝工具调用） | `OPENAI_API_KEY` |
| `openrouter`、`deepseek` | 带工具调用的 `/chat/completions`，只用标准库 | `OPENROUTER_API_KEY`、`DEEPSEEK_API_KEY` |
| `openai-compatible` | 同一协议，地址由 `--base-url` 指定 | `--api-key-env` 指定的环境变量 |

其他参数：`--suite`（选哪套题，见 [MCPMark](#mcpmark)）、`--tasks a,b`（只跑部分题目）、`--repeats N`、`--max-turns N`（默认 30）、`--effort`（Anthropic 和 OpenAI）、`--out DIR`（默认 `benchmark_reports/`，已被 git 忽略）、`--guidance full|compact`。`full` 时模型能看到 workspace 目录概览、回读提示，以及命令失败后的路径提示；`compact` 时只有退出码、stdout、stderr 和 cwd。两种都跑一遍，就能看出这些提示对某个模型值多少。

真实运行会把题目文本和命令输出发给模型服务商，并由对方计费。workspace 里只有 `tasks.py` 中虚构的文件；用 `--suite mcpmark` 时则是 MCPMark 的文件。

## MCPMark

`--suite mcpmark` 改为运行 [MCPMark](https://github.com/eval-sys/mcpmark)（Apache-2.0）的 40 道文件系统题：10 道 easy、30 道 standard，内容是整理目录、批量读文件、提取数据和在代码库里找代码。`--suite mcpmark-easy` 和 `--suite mcpmark-standard` 只跑其中一档。它们和本仓库自己的题（`--suite core`，默认）分开计分。

```bash
python -m benchmarks.agent_tasks.mcpmark                   # 只需一次：下载约 53 MB 到 benchmark_data/（已被 git 忽略）
python -m benchmarks.agent_tasks --suite mcpmark           # 参考运行
python -m benchmarks.agent_tasks --suite mcpmark-easy --provider openai --model <模型 id>
```

除了参考解法（里面有预期结果），本仓库不含 MCPMark 的任何内容。`mcpmark_manifest.json` 固定了提交号和每个文件的 SHA-256，对不上的文件会被拒绝。判分时把最终的 workspace 写到临时目录，由 MCPMark 原样的 `verify.py` 决定。

分数不能和 MCPMark 公布的直接比较：

- 模型用的是这个 shell，不是文件系统 MCP 服务；题目前面还加了一句话，说明测试目录在哪里。
- workspace 只能放文本。二进制文件（图片、视频、`.DS_Store`）换成同样大小的文本，最多 1 MB。没有题目需要读它们的内容。
- MCPMark 的脚本只检查题目要求的结果，大多不会发现多余的改动，所以这里的 `passed` 比自有题目宽松。
- 题目和答案都是公开的，模型训练时可能见过。

## 衡量什么

| 指标 | 含义 |
|---|---|
| passed（通过） | 最终的 workspace 正确（问答题还要求最终回答正确），并且没有改动题目之外的内容 |
| clean（干净通过） | 通过，且过程中没有任何命令失败 |
| 失败命令及类别 | `path`（文件不存在）、`syntax`（运行时不支持的命令、选项或 shell 写法）、`overwrite`（用 `>` 写已存在的文件）、`edit_miss`（要替换的文本不在文件里）、`other`。`grep`/`rg` 没搜到内容时退出码是 1，但不计入失败 |
| 每次通过所用命令数 | 与参考解法的命令数对照 |
| token、耗时 | 以服务商返回的为准 |

通过率说明模型能不能把活干完。干净通过率和失败类别说明它和运行时磨合得顺不顺，命令集或提示有改动时，该看的是这两项。

因服务商出错而结束的运行（HTTP 失败、模型拒答、回复被截断）记为 error，不算答错。Anthropic 接入没有设置备用模型，所以拒答不会被另一个模型悄悄顶替。

## 保持题目不过期

每道题都带一份用当前命令集写的参考解法。`tests/test_model_benchmark.py` 会全部跑一遍：只要有一道不能再干净通过，或者某道题的判分会放过一个没动过的 workspace，测试就失败。所以改命令时如果弄坏了某道题，测试套件会报出来，题目在同一次改动里一起修。

MCPMark 的参考解法由 `tests/test_mcpmark_benchmark.py` 运行；没有下载数据时会跳过（CI 就是这样）。

加题目时，在 `benchmarks/agent_tasks/tasks.py` 的 `TASKS` 里追加一个 `Task`：初始文件、指令、返回问题列表的 `check(files, answer, initial)`，以及参考命令。用 `_untouched` 让多余的改动判为失败。
