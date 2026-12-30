# 性能评测

[English](performance-benchmark.md)

`benchmarks/performance` 回答两个问题：虚拟 shell 有多快；同样的命令，它和真实 shell 有什么差异。它不调用模型，也不需要 Redis 或数据库服务。它不属于安装包的一部分。

```bash
python -m benchmarks.performance                         # 全部，约半分钟
python -m benchmarks.performance --parts speed,parity    # 只跑其中几部分
python -m benchmarks.performance --sizes 100,1000,5000   # 换一组 workspace 大小
python -m benchmarks.performance --no-local              # 不在本机执行任何命令
```

其他参数：`--documents N`（速度部分的文件数，默认 500）、`--repeats N`（默认 30）、`--threads 1,4,8`、`--guidance full|compact`、`--out DIR`（默认 `benchmark_reports/`，已被 git 忽略）。每次运行写一份 JSON 和一份 Markdown 报告。

## 四个部分

| 部分 | 衡量什么 |
|---|---|
| `speed` | 18 条命令（读取、搜索、管道、写入、复制、命令链）在虚拟 shell 和 bash 里的中位数与 p95 |
| `scaling` | 其中一部分命令，加上宿主调用（`ensure`、`read_file`、`write`、`append`、`flush`、`run`），在不同文件数下的耗时 |
| `concurrency` | 多线程时每秒执行的命令数：共用一个 workspace，以及各用各的。失败的命令会计数 |
| `parity` | 77 条命令在两边各跑一次，每次都用全新的文件，对比退出码、输出和执行后的文件 |

## 怎么看速度数字

本机测两种方式。*new bash* 每条命令启动一次 `bash -c`，编程 agent 的 shell 工具就是这样做的。*open bash* 让一个 shell 一直开着，省去启动 shell 的时间，但仍要启动它调用的程序。虚拟 shell 不启动进程，所以小命令更快；对大文件做管道处理时，活是 Python 干的，可能比真实工具慢。

- 虚拟 shell 用的是进程内存储。可用 `python scripts/bench_operations.py --store redis --redis-url …` 测量 Redis 开销。大工作区启用分片后，后续命令可以复用未变化的分片。
- 没有写真实数据库：`flush` 的数字对应内存仓储。PostgreSQL 用 `scripts/run_pg_benchmark.py` 测。
- 本机的文件都在操作系统缓存里，冷磁盘会更慢。
- 只比较同一台电脑上的报告。

## 大目录评测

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

脚本读取和追加大目录里的最后一个文件，在同一目录新建文件，再给旁边的小目录树改名。重复操作报告中位数和第 95 百分位耗时。初始化和最后一次 `flush` 分别单独计时。随后脚本执行 `refresh`，从仓储重新读取并核对改动。加 `--ensure` 可测常规初始化，默认使用批量导入。

前两次 Redis 测试使用内存仓储，对比关闭和开启分片时的开销。每次使用独立命名空间。每个冷读样本都创建一个空的进程内分片缓存。`cold_snapshot` 测量取回 Redis 镜像并定位最后一个文件的时间，`cold_snapshot_ms` 是其中位数。`cold_read_file` 计时整个宿主 API 调用，包含两种持久化模式下的 SQL 校验。两项都复用连接和已存在的 Redis 镜像，不包含进程启动、空 Redis 的 SQL 重建或冷磁盘读取。其余操作先预热再计时。每轮都使用精简的 Shell 输出，禁用异步日志队列和自动落盘，并仅在当前进程内调高节点上限。

最后四次 Redis 测试均使用临时 SQLite 文件、外键约束和 WAL。前三次依次比较关闭分片、旧版 JSON 分片（`--legacy-shards`）和新版按需解码分片。三次均启用相同的历史、Agent 状态和变更日志持久化逻辑。同步模式的写入耗时包括 SQL 提交和 Redis 发布，此时 `flush_ms` 只衡量确认没有待保存改动的开销。最后一次测量后台模式在前台提交恢复记录的开销，并单独计时最后的落盘。两种模式的 Shell 命令耗时均包含 SQL 日志。用相同文件数和硬件比较，不要将本机 SQLite 数字当作远程 PostgreSQL 延迟。

## 怎么看行为对比

| 结果 | 含义 |
|---|---|
| `same` | 输出、退出码、文件都一样 |
| `final_newline`、`spacing`、`order` | 只差末尾换行、空格对齐或行的顺序 |
| `paths` | 真实命令按输入的写法输出路径，这里输出完整路径 |
| `message` | 效果一样；真实命令不出声，虚拟 shell 会报告一行 |
| `output`、`exit_code`、`files` | 输出不同、失败的退出码不同、执行后的文件不同 |
| `vfs_fails`、`local_fails` | 只有这一边的退出码非零 |
| `not_installed` | 本机没有这个程序（常见的是 `rg`），没有对比 |

有意为之的差异，会在用例的 `by_design` 字段写明原因，报告里单独列出。剩下的 "Different otherwise" 才是需要看的清单。本机的工具也不一样：macOS 是 BSD 版，Linux 是 GNU 版，所以同一个提交的结果可能略有不同。

## 安全与加用例

在本机执行的命令只来自 `benchmarks/performance/cases.py`，在临时目录里运行，结束后删除。不要把模型报告里的命令喂给它：那些命令会以你的权限真的执行。路径用相对路径，这样两边的命令文本相同。

`tests/test_performance_benchmark.py` 会把每个用例跑一遍，不对耗时做断言。

### 大量写入积压

```bash
python scripts/bench_large_workspace.py --store redis --repository sqlite --files 350 --backlog-bytes 8192
```

暂停后台线程，连续创建指定数量的文件。脚本记录最先和最后 50 次写入的中位耗时，以及恢复表 INSERT 和 UPDATE 语句的字符串参数总字节数。该数值不代表物理磁盘写入量。最后清空本次测试的 Redis 命名空间，计时恢复和落盘，并核对所有文件。
