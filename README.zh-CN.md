# `iruka_vfs`

[English Version](./README.md)

`iruka_vfs` 是一个面向 agent 编辑流程的独立虚拟文件系统运行时。

它负责：

- workspace 运行时状态
- 虚拟文件和目录
- shell 会话与命令日志
- 缓存与 checkpoint 流程

它不负责宿主业务概念，例如 `Conversation`。

## 快速开始

推荐先看两份文档：

- 架构分层：[docs/architecture.md](docs/architecture.md)
- API 接入与三种模式：[docs/api_integration.md](docs/api_integration.md)

如果你只关心怎么接，优先看 `docs/api_integration.md`。

`redis` 是可选依赖，按运行模式安装需要的部分：

```bash
pip install iruka-vfs                      # ephemeral-local：不需要 Redis 和数据库服务
pip install "iruka-vfs[redis]"             # ephemeral-redis
pip install "iruka-vfs[redis,postgres]"    # persistent（postgres 会安装 psycopg 3；任何 SQLAlchemy 支持的驱动都可以）
```

从源码目录安装时同样可以写 `pip install -e ".[redis]"`。没装这个包却使用 Redis 模式时，会抛出指明该安装项的 `RuntimeError`。SQLAlchemy 仍是必需依赖：所有模式都要用到 ORM 模型和会话类型。

开发环境建议：

```bash
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -e .[dev]
python3 -m pytest
```

快速检查：

```bash
python3 -m compileall iruka_vfs examples/standalone_sqlite_demo.py
```

## 三种运行模式

当前推荐的运行模式如下：

| 模式 | WorkspaceStateStore | VFSRepositories | 依赖 | 适用场景 |
| --- | --- | --- | --- | --- |
| `persistent` | Redis | pgsql | Redis + PostgreSQL | 正式环境、可恢复、可持久化 |
| `ephemeral-local` | 本机内存 | memory | 无外部依赖 | 本地开发、demo、最轻量接入 |
| `ephemeral-redis` | Redis | memory | Redis | 多实例共享运行态、但不落库 |

推荐选择：

- 要正式持久化：`persistent`
- 要最轻量 demo：`ephemeral-local`
- 要共享运行态但不想落库：`ephemeral-redis`

### 写入何时算落盘

使用内置 `persistent` 配置时，两种模式都会先提交 SQL，再将工作区镜像发布到 Redis。选择模式时，主要考虑其他系统需要何时从数据库的正式表读到最新内容。

| `durability` | 操作成功返回时 | 文件、历史和 Agent 表何时更新完毕 |
| --- | --- | --- |
| `"background"`（默认） | SQL 中每个工作区用恢复清单和按需拆分的节点记录保存待落盘改动，变更事件和命令日志也已写入各自的表。 | 后台落盘完成，或 `workspace.flush(db)` 返回 `True` 时。 |
| `"sync"` | 正式表的改动、变更事件和命令日志已在同一事务中提交。 | 立即。 |

```python
from iruka_vfs import build_profile_persistent_dependencies, configure_vfs_dependencies

configure_vfs_dependencies(
    build_profile_persistent_dependencies(settings=settings, durability="sync")
)
```

`VFSDependencies` 和 `build_profile_dependencies` 也接受同一参数。这些保证适用于内置模型、`pgsql` 或 `sqlalchemy` 仓储和 Redis，需要支持独立连接的数据库并启用事务。可使用 PostgreSQL 或文件型 SQLite。临时配置与自定义适配器的持久化行为取决于各自实现。

两种模式都会保存文件正文与版本号、限额内的历史版本、工作区元数据、工作目录和命名 Agent 的任务引导。Redis 恢复可用后，库会在下次加载工作区时从 SQL 修复缺失或回退到旧版本的镜像。加锁和发布镜像仍需 Redis。实时通知可能遗漏，可从 SQL 回放变更。

**每条返回结果的 Shell 命令都有正数 `command_id`**，指向 `virtual_shell_commands` 中已提交的日志，包含只读命令和退出码非零的命令。整条命令链的日志与改动一同提交。即使后续步骤失败，前面成功的步骤也可能已生效。`agent_session` 内每次 `shell.run(...)` 单独提交。评估开销时，请计入读取时的 SQL 检查，以及每次宿主写入和每条命令的事务成本。

捕获 `iruka_vfs.WorkspaceDurabilityError` 后，先检查 `exc.committed`，再决定是否重试。

| 取值 | 处理方式 |
| --- | --- |
| `False` | 本次操作未提交。排除原因后可按需重试。 |
| `None` | SQL 提交结果未知。先读取文件并核对版本，再决定是否重试。 |
| `True` | SQL 已提交。重新读取工作区即可修复镜像，重复执行 `append` 可能导致内容重复。 |

`flush()` 无法判断上一次操作是否已提交。

**两种模式升级前**，都要先暂停写入，用旧版后台配置确认 `workspace.flush(db)` 返回 `True`，再停止所有旧版进程。请从 `iruka_vfs.sqlalchemy_models` 导入 `Base`，用 `Base.metadata.create_all(engine)` 或 [PostgreSQL 迁移脚本](sql/virtual_fs_sync_postgresql.sql) 安装六张附加表。若要导入旧历史和命名 Agent 状态，请保留完整的 Redis 快照，重新打开工作区前先阅读[升级指南](docs/api-upgrade-guide.zh-CN.md)。

## 仓库结构

```text
iruka_vfs_repo/
  iruka_vfs/
  examples/
  tests/
  docs/
  README.md
  README.zh-CN.md
  HOST_ADAPTER.md
  HOST_ADAPTER.zh-CN.md
  pyproject.toml
```

当前包分层和依赖方向见 [docs/architecture.md](docs/architecture.md)。

这轮重构后，项目结构可以理解为：

- 对外入口：`iruka_vfs/__init__.py`、`iruka_vfs/workspace.py`
- workspace facade 和工厂：`iruka_vfs/sdk/`
- 编排层：`iruka_vfs/service_ops/`
- 执行层：`iruka_vfs/runtime/`
- mirror / pathing / cache / repository 内部实现：`iruka_vfs/mirror/`、`iruka_vfs/pathing/`、`iruka_vfs/cache/`、`iruka_vfs/sqlalchemy_repo/`
- 为兼容旧 import 保留的 facade：`service.py`、`command_runtime.py`、`memory_cache.py`、`paths.py`、`sqlalchemy_repositories.py`、`workspace_mirror.py`

## 对外 API

推荐使用的入口：

- `iruka_vfs.build_profile_dependencies(...)`
- `iruka_vfs.build_profile_persistent_dependencies(...)`
- `iruka_vfs.configure_vfs_dependencies(...)`
- `iruka_vfs.create_workspace(...)`
- `workspace.ensure(db)`
- `workspace.run(db, "...")`
- `workspace.agent_session(db)`
- `workspace.append(db, path, content)`
- `workspace.write(db, path, content, overwrite=True)`
- `workspace.edit(db, path, old_text, new_text, replace_all=False)`
- `workspace.read_file(db, path)` / `workspace.read_directory(db, path)`
- `workspace.file_tree(db, path="/workspace")`
- `workspace.flush()`
- `workspace.close(db)`
- `workspace.history(db, path)` / `workspace.restore(db, path, version)`
- `workspace.on_change(callback)` / `iruka_vfs.add_change_listener(callback)`
- `workspace.read_changes(db, *, after=0, limit=100)` 和 `workspace.deliver_changes(db, *, consumer, callback, limit=100)`
- `workspace.recover_change_cursor(db, *, expired, resume_from)` 用于恢复已过期的命名消费者游标
- `iruka_vfs.list_dead_letter_workspaces()` / `iruka_vfs.retry_dead_letter_workspace(workspace_id)`
- `iruka_vfs.service.snapshot_virtual_fs_cache_metrics()`

最小接入示例：

```python
from iruka_vfs import build_profile_dependencies, configure_vfs_dependencies

configure_vfs_dependencies(
    build_profile_dependencies(
        settings=settings,
        runtime_profile="ephemeral-local",
    )
)
```

## 推荐接入方式

推荐的二方包接入模式是：

1. 在进程启动时完成依赖配置
2. 为一个 agent 创建一个 workspace 对象
3. 通过 `workspace_files` 注入初始文件
4. 通过 `workspace.run(db, "...")` 执行命令
5. 后台模式下，其他系统需要从正式表读取最新数据时，请检查 `workspace.flush()` 的返回值

更详细说明见：

- 宿主侧适配契约：[HOST_ADAPTER.zh-CN.md](HOST_ADAPTER.zh-CN.md)
- API / Redis / 内存 / pgsql 接入：[docs/api_integration.md](docs/api_integration.md)

## Agent 接入路径

推荐的 Agent 接入方式是：

1. 进程启动时调用 `configure_vfs_dependencies(...)`
2. 为一个 agent / workspace 构造一个 `VirtualWorkspace`
3. 可选：先调用 `workspace.ensure(db)` 把 workspace 物化出来（初始文件很多时用 `workspace.bootstrap_snapshot(db)`，效果相同但按批插入）
4. 用 `workspace.run(db, "...")` 执行虚拟命令
5. 宿主侧文件访问使用 `workspace.write(...)`、`workspace.edit(...)`、`workspace.read_file(...)`、`workspace.read_directory(...)`、`workspace.file_tree(...)`
6. 后台模式下，检查 `workspace.flush()` 的返回值，确认所有批次已落盘

后台模式下，`run` 在每条命令结束时请求落盘。使用 `agent_session` 时，整段代码结束后请求落盘一次。`flush()` 返回 `False` 时，后台线程会重试落盘。使用内置持久化配置时，每条命令都已单独提交了 SQL 事务。

```python
with workspace.agent_session(db) as shell:
    shell.run("cat /workspace/files/document_123.md")
    shell.run("edit /workspace/files/document_123.md --find foo --replace bar")
# 后台模式下，即使代码块抛出异常，这里也会请求落盘。
```

如果一个 agent 回合跨越多个请求，可逐条调用 `workspace.bash(db, "...")`。后台模式下，回合结束时调用 `workspace.flush()` 并检查返回值。见[升级指南](docs/api-upgrade-guide.zh-CN.md)。

多个 agent 可以共用一个 workspace。给每个 agent 一个名字，它就有自己的当前目录和任务引导，文件是同一份：

```python
workspace.run(db, "cd drafts && ls", agent="writer")
workspace.run(db, "grep -rn TODO .", agent="reviewer")      # 仍在 /workspace
with workspace.agent_session(db, agent="writer") as shell:  # 回到 /workspace/drafts
    shell.run("cat outline.md")
```

两种持久化模式下，即使没有改动文件，`cd` 或更新任务引导的回读操作也会提交命名 Agent 的状态。重新打开工作区后可以继续上次的任务。当前目录被删除时，Agent 会回到 `/workspace`。

不同线程和进程可以同时发起请求。工作区锁保证 Agent 命令和宿主写入逐条执行。`enter_agent_mode` 和 `enter_host_mode` 已弃用。

后台模式下，`workspace.ensure(db)` 会自动启动落盘线程。

虚拟 shell 现在还提供内置 `help` 命令。如果 agent 运行时忘记支持哪些能力，可以直接执行 `workspace.run(db, "help")`，读取返回的 `stdout` 或 `artifacts["supported_commands"]`。每次 bash 返回里也会带上 `workspace_outline`、`workspace_bootstrap`、`unique_filename_index`、`path_shortcuts` 和 `discovery_hint` 用于路径发现；同时还会带上 `task_guidance`、`verification_hint`、`modified_paths` 用于长链路任务的收尾核对。解析失败时还会暴露结构化的 `artifacts["parse_error"]`，其中也包含不支持的多 heredoc 写入链的改写模板。

推荐给 agent 注入的最小 prompt：

```text
你当前处在虚拟 workspace 中，不是完整操作系统 shell。

只能通过 workspace.run(db, "...") 使用这些命令：
pwd, cd, ls, cat, nl, find, rg, grep, status, verify, wc, mkdir, touch, cp [-r], mv, rm [-r] [-f], rmdir, head, tail, sort, uniq, cut, tr, sed, awk（计算和打印；程序内不能读写文件、执行命令或自定义函数）, diff, tee, basename, dirname, edit, patch, tree, xargs, echo, printf, true, false, test, help
需要查看类型/大小/版本号/修改时间时，使用 `ls -l`。
`command ls docs` 按名称排序，隐藏点文件，目录名末尾不加斜杠。
需要保留 `docs/a` 这样的路径并显示行号时，使用 `command grep -rn needle docs`。搜索目录要显式加 `-r`。
只有 `command ls` 和 `command grep` 支持此前缀，均在虚拟 shell 内执行。
知道文件名但不知道具体路径时，先用 `find /workspace -name 文件名`。
路径未知时，推荐顺序是：`find /workspace -name 文件名` -> `cat` -> `edit` / `patch`。
`find` 中 `!` 优先级最高，其次是与，最后是或。多个备选条件先分组，再接一个末尾动作，例如 `find . -type f \( -name '*.tmp' -o -name '*.bak' \) -print`。
需要按文件统计匹配次数时，优先使用 `grep -c PATTERN 路径` 或 `rg -c PATTERN 路径`。
需要带行号的匹配结果时，优先使用 `grep -n PATTERN 路径`。
读长文件的一部分时，用 `sed -n 'START,ENDp' 文件`（闭区间行范围，不支持其他 sed 形式）；看最新的几行用 `tail -n 行数 文件`。
文件管理类操作里，`mv` 和 shell 一样会替换已存在的文件（`mv -n` 保留它；被替换的内容留在文件历史里），而 `cp` 和 `>` 不会替换已有文件（`>|` 才覆盖）。

写入规则：
- 只能写 /workspace 下的路径
- > 不会覆盖已有文件
- >| 才表示显式覆盖
- >> 表示追加
- 多行写文件时可以使用：cat <<'EOF' > /workspace/file ... EOF
- `edit` / `patch` 也支持单个 heredoc 输入
- 单条 raw command 里不要串多个 heredoc 写入块；需要用 `;` 或 `&&` 拆成两条命令
- 支持 `cmd || other`、`2>/dev/null`，以及分组 `( a; b )` / `{ a; b; }`（后面可以接 `| cmd` 或 `> file`）
- 避免使用 `&>`、`$(...)` 和反引号命令替换等不支持的语法

多文件任务结束前：
- 可以先执行 `status`
- 看一下 `task_guidance["verification"]["pending_verification_paths"]`
- 或直接执行 `verify`
- 按 `suggested_readback` 再 `cat` 一次核对
- 最终回答时优先复用 `modified_paths` 或 `task_guidance["verification"]["changed_paths"]`

如果不确定支持什么，先执行：help
```

内置持久化配置在后台模式下的核心调用链如下。

```text
create_workspace(...)
  -> sdk.workspace_factory.create_workspace(...)
  -> VirtualWorkspace

VirtualWorkspace.run(...)
  -> integrations.agent.shell.run_virtual_bash(...)
  -> mirror.mutation.execute_workspace_mirror_transaction(...)
  -> runtime.executor.run_command_chain(...)
  -> mirror.durability._save_changes(...)          # 提交待落盘改动、事件和命令日志
  -> store.set_workspace_mirror(...)               # 发布变动后的镜像
  -> VirtualWorkspace.flush(db)

VirtualWorkspace.flush(db=None)
  -> service_ops.file_api.flush_workspace(...)
  -> mirror.serialization.peek_workspace(...)
  -> mirror.background.validate_background(...)     # Redis 未显示待落盘改动时也会核对 SQL
  -> mirror.checkpoint.run_checkpoint_cycle(...)
  -> mirror.checkpoint.flush_workspace_mirror(...)
```

## 理想 SDK 形态

```python
from iruka_vfs import build_workspace_seed, create_workspace

workspace = create_workspace(
    workspace=workspace_model,
    tenant_id="tenant-a",
    workspace_seed=build_workspace_seed(
        runtime_key="conv:1001",
        tenant_id="tenant-a",
        workspace_files={
            "/workspace/files/document_123.md": load_document_text(),
            "/workspace/docs/brief.md": "# Brief\n\nSeeded from Python.\n",
            "todo.txt": "- inspect outline\n",
        },
    ),
)

workspace.ensure(db)
workspace.write(db, "/workspace/docs/generated.md", "hello from host")
workspace.edit(db, "/workspace/docs/generated.md", "hello", "hello again")
content = workspace.read_file(db, "/workspace/docs/brief.md")
files = workspace.read_directory(db, "/workspace/docs")
tree = workspace.file_tree(db, "/workspace/docs")
result = workspace.run(db, "cat /workspace/files/document_123.md")
if not workspace.flush():
    raise RuntimeError("尚未确认 workspace 保存成功")
```

同一 workspace 的 handle 可以跨回合复用。并发调用时，每个线程使用自己的数据库会话。

持久化 workspace 会记录已导入的种子文件路径。移动或删除文件并保存后，重新打开 workspace 或在 Redis 镜像过期后重建，都不会把旧路径下的文件补回来。需要恢复时请显式写入文件。

后台模式下，要在下次落盘前读取最新改动，请使用工作区 API。直接查询 `virtual_file_nodes` 可能仍会读到先前的内容。

### 持续写入与销毁

agent 工作期间宿主可以写入：`write`、`edit`、`append` 各自在 workspace 锁内执行，不会和正在执行的命令交错。`append` 专门用来持续往文件里追加，因为它把读取、拼接、写回放在一步里完成。

```python
with workspace.agent_session(db) as shell:
    workspace.append(db, "/workspace/meeting/transcript.md", "[00:41] Dana: 周五发布\n")
    shell.run("tail -n 20 /workspace/meeting/transcript.md")
```

读取、拼接、写回在 workspace 锁内完成，所以追加不会和正在执行的命令交错，并发追加也不会丢内容。`append` 接受 `/workspace` 下的任意路径，文件和父目录不存在时会创建。

`workspace.close(db)` 会释放运行时镜像及相关缓存。使用持久化仓储时会先保存所有批次。如果保存失败，或释放前又有未保存的改动，调用会抛出异常并保留运行时状态。暂停写入、解决保存错误后，可用原 handle 重试。使用内存仓储（`ephemeral-local`、`ephemeral-redis`）时会直接丢弃节点、session 和命令日志。成功关闭后要重新打开，请新建 handle。

内置 SQL 命令日志按租户和工作区跨会话保留最近 `VFS_COMMAND_LOG_MAX_ENTRIES` 条记录（默认 `10000`，`0` 表示不限）。下一条命令会在同一事务内按命令 ID 清理超限记录。需要长期审计时请先归档或关闭清理。内存命令日志只保留最新的 `VFS_IN_MEMORY_COMMAND_LOG_MAX` 条（默认 2000）。

后台模式下，`ensure(db)` 成功后会准备好 `workspace.flush()` 使用的数据库连接工厂。

新建 handle 后如果只想保存，第一次请调用 `workspace.flush(db)`。未绑定的 handle 调用 `flush()` 会记录警告并返回 `False`，即使本进程中其他 handle 已经用过该数据库。`ensure(db)` 等调用绑定数据库后，可直接用 `flush()`。给已绑定的 handle 传入另一数据库的会话会抛出 `ValueError`。

## 限额与返回值大小

每条命令的返回值都带着目录概览和路径提示。它们帮助 agent 找文件，但每次调用都要花 token。有两个控制手段：

- 在 `workspace.run(...)`、`workspace.agent_session(...)`、`shell.run(...)`、`workspace.bash(...)` 上传 `guidance="compact"`，返回值里就不带目录概览和路径提示，只保留 `stdout`、`stderr`、`exit_code`、`cwd`、命令自身的 `artifacts`，以及任务跟踪字段（`task_guidance`、`verification_hint`、`modified_paths`）。常见用法是一个回合开头用一次 `"full"`，之后都用 `"compact"`。
- `"full"` 模式下，目录概览最多 `VFS_OUTLINE_MAX_ENTRIES` 行，超出时会注明。

限额都通过环境变量设置，在 import 时读取；设为 `0` 表示关闭该项：

| 变量 | 默认值 | 作用 |
|---|---|---|
| `VFS_MAX_FILE_BYTES` | 8 MiB | 会让文件超过此大小的写入失败。宿主调用抛 `WorkspaceLimitError`（`ValueError` 的子类），shell 命令退出码为 1 |
| `VFS_MAX_WORKSPACE_NODES` | 10000 | workspace 里的文件和目录达到这个数量后，再新建会失败。出错方式和单文件大小限制相同 |
| `VFS_MAX_WORKSPACE_BYTES` | 64 MiB | 所有文件内容的 UTF-8 字节总数。写入使总字节数增加且超过上限时，即使字符数没变也会失败 |
| `VFS_COMMAND_MAX_OUTPUT_CHARS` | 100000 | 返回的 `stdout` / `stderr` 在此处截断，附带说明和 `artifacts["output_truncated"]`。命令内部的管道仍能看到完整文本 |
| `VFS_OUTLINE_MAX_ENTRIES` | 80 | `workspace_outline` 的行数 |
| `VFS_REGEX_MAX_PATTERN_CHARS` | 512 | `rg` / `grep` 模式的最大长度 |
| `VFS_REGEX_REJECT_NESTED_REPEAT` | 开 | 拒绝“重复的分组里再嵌套重复”的模式，例如 `(a+)+`、`(.*a){20}` |
| `VFS_SEARCH_TIME_BUDGET_SECONDS` | 5 | 搜索在行与行之间检查这个时限，超时后以退出码 1 停止 |
| `VFS_FAILURE_LOG_MAX_CHARS` | 300 | 失败命令的 ERROR 日志里，命令和 stderr 的最大长度 |

新建 workspace 时，`ensure(db)` 和 `bootstrap_snapshot(db)` 都会在建树前检查单文件大小、节点数和总字节数。两个种子路径规范化后指向同一个文件时会抛出 `ValueError`。重建镜像时，只把实际新增的文件和目录计入原有用量。调低上限后，仍可重新打开没有新增内容的旧 workspace。

模式检查是启发式的。它会拒绝一些无害的模式，也拦不住所有慢模式：`(a|aa)+$` 这类分支重叠的模式能通过，而时限无法打断卡在单独一行里的匹配。

后台落盘失败现在会在 `iruka_vfs.mirror.checkpoint` 上记录日志：每次重试一条 WARNING，进入死信时一条 ERROR。

### 大型 Redis 镜像

节点数达到 `VFS_REDIS_SHARD_MIN_NODES`（默认 `4096`）时，内置 `VFSFileNode` 模型会把节点、路径和目录索引分片写入带版本号的 Redis 哈希字段。新写入的节点和路径分片会按需压缩。冷读会取回全部分片，访问时再解码。后续读取先核对版本，只获取本地缺失或已变化的分片。小型工作区和自定义节点模型继续使用原格式。

| 设置 | 作用 |
| --- | --- |
| `VFS_REDIS_SHARD_MIN_NODES=0` | 停止新写入使用分片格式。当前版本仍可读取已有分片。 |
| `VFS_REDIS_SHARD_CACHE_BYTES=33554432` | 每个进程的默认缓存预算，按压缩前的 UTF-8 序列化字节数计。解码后的实际内存占用可能更高。设为 `0` 关闭分片缓存。 |

所有进程请使用同一版本。旧客户端可能无法读取新的分片格式。降级前请参考[升级指南](docs/api-upgrade-guide.zh-CN.md)。

### Redis 键过期

使用 Redis 状态存储时，workspace 的镜像键在 `VFS_REDIS_MIRROR_TTL_SECONDS`（默认 7 天）内没有写入就会过期。没有调用 `close` 的 workspace 不会一直占着 Redis 内存。

- 只有干净镜像会因 TTL 到期而过期。有待保存的改动或待确认的批次时，镜像键不设 TTL。请防止 Redis 淘汰数据，尤其是无法从 SQL 恢复的配置。
- 每次写入镜像都会重新计时。
- `persistent` 模式下，过期的镜像会在下一次调用时从数据库重建。
- `ephemeral-redis` 模式下，仓储在单个进程的内存里。过期之后只有那个进程还能重建这个 workspace，对其他进程来说它已经不存在。
- 把该变量设为 `0`，镜像会一直保留到 `close`。

结束一个 workspace 仍然应该调用 `workspace.close(db)`。过期只是给被遗弃的 workspace 兜底。

### 文件历史与恢复

每个文件会保留最近几个版本，宿主或 agent 改坏了可以撤回。

```python
workspace.history(db, "/workspace/notes/plan.md")
# [{"version": 3, "current": True, "chars": 120},
#  {"version": 2, "current": False, "chars": 96, "replaced_at": "2026-12-19T08:15:02+00:00"},
#  {"version": 1, "current": False, "chars": 40, "replaced_at": "..."}]

workspace.history(db, path, include_content=True)   # 每条记录多一个 "content"
workspace.restore(db, "/workspace/notes/plan.md", 1)
# {"operation": "restore", "path": ..., "version": 4, "restored_from": 1, "changed": True}
```

- `write`、`edit`、`append` 或 Shell 命令改变文件内容时，先前版本会按限额保留。
- `restore` 把旧内容作为一个新版本写回去，所以恢复操作本身也能撤回。它是宿主写入，模式规则和 `edit` 相同。恢复当前版本不产生变化；版本不存在时抛 `LookupError`。
- 使用内置 SQL 仓储和 Redis 时，两种模式在 `close(db)`、镜像过期或 `refresh(db)` 后都能找回限额内的历史。同步模式按需读取旧版本。后台模式先将历史写入 SQL 恢复记录，最后一批落盘时再更新 `virtual_file_versions`。删除文件会同时删除它的历史，重新创建同名文件也无法找回。
- `VFS_FILE_HISTORY_MAX_VERSIONS`（默认 `5`）限制每个文件保留的旧版本数，设为 `0` 可停止记录新历史。`VFS_FILE_HISTORY_MAX_CHARS`（默认 `2097152`）限制整个工作区的历史正文字符数。超限时先移除最旧的记录，单个版本超过上限时跳过该版本。
- 临时工作区仅在运行时镜像中保留历史。关闭、过期或替换镜像都会丢失这些版本。

### 变更通知

```python
import iruka_vfs

def on_change(event):
    # {"workspace_id": 7, "tenant_id": "acme", "kind": "modified",
    #  "path": "/workspace/notes/plan.md", "node_type": "file", "version": 4}
    queue.put_nowait(event)

stop = workspace.on_change(on_change)             # 只听这个 workspace
stop_all = iruka_vfs.add_change_listener(on_change)   # 听所有 workspace；可用 workspace_id= / tenant_id= 过滤
...
stop()
```

- `workspace.on_change` 只接收同一数据库、同一租户、同一 workspace ID 的变更。可以提前订阅，handle 绑定数据库后开始接收，取消订阅、成功关闭或回收 handle 后停止。跨数据库监听请用 `add_change_listener`。
- `kind` 是 `created`、`modified`、`deleted` 或 `moved`；移动时还带 `old_path`。移动或删除目录只报告目录本身，不逐个报告其下的文件。删除时 `version` 为 `None`。
- 事件在变更存好之后才发出，宿主调用和 agent 命令都一样。初始化、读取、以及被拒绝的写入不产生事件。
- 监听函数在做出变更的线程里执行，此时 workspace 仍然持锁。请保持简短，把工作交给队列，不要在里面回调同一个 workspace。监听函数抛出的异常会记录到 `iruka_vfs.change_events`，不影响写入。
- 监听函数接收本进程的改动。Redis 还可以把变更以 JSON 发布到 `iruka_vfs.workspace_changes_channel()`（`{namespace}:vfs:changes`）。通知不保证送达。订阅方断线或写入进程在 SQL 提交后、发布前退出，都可能导致遗漏。设为 `VFS_REDIS_PUBLISH_CHANGES=0` 可关闭发布。

### 从 SQL 回放变更

使用内置 SQL 仓储和 Redis 时，两种模式都会在文件变动的同一事务中提交对应事件。后台模式在 `flush(db)` 之前就可回放，落盘时不会重复记录。日志和实时通知共用 `event_id`（十六进制 UUID）和从 1 开始递增的工作区序号 `sequence`。只改变 Agent 状态不产生文件事件。关闭 Redis 发布后，库仍会记录变更日志。

以下两个方法在 Redis 离线时仍可用。每次最多处理 `limit` 条，默认 100，取值范围为 1 到 1000。

```python
# 按序号分页读取，不改变消费者的进度。
page = workspace.read_changes(db, after=0, limit=100)
if page:
    next_page = workspace.read_changes(db, after=page[-1]["sequence"], limit=100)

def update_index(event):
    # 由宿主的索引服务在同一事务中记录事件 ID 并应用变更。
    index.apply_once(event["event_id"], event)

handled = workspace.deliver_changes(db, consumer="search", callback=update_index)
```

再次调用 `deliver_changes` 可处理下一批。每条事件的同步回调正常返回后，库会立即在 SQL 中提交该消费者的进度。处理失败时请抛出异常。投递会停止，异常会传给调用方，下次使用相同名称调用时从未确认的事件继续。同一工作区内，不同消费者名称各自记录进度。

**保留期内按至少一次语义投递。** 如果回调已生效但确认前进程退出，或多个调用共用同一消费者名称，就可能重复处理事件。请按 `event_id` 去重。

**回放范围受保留条数限制。** 每个工作区保留最近 `VFS_CHANGE_JOURNAL_MAX_EVENTS` 条变更事件，默认 `10000`，设为 `0` 可取消上限。写入新事件的事务会同时清理超限记录，进度落后的消费者也无法阻止清理。事件只含元数据，不含文件正文。确认事件和关闭工作区都不会清理日志。这项限制只影响变更事件。

如果要读的事件已被清理，新接入或进度落后的消费者会收到 `iruka_vfs.ChangeHistoryExpired`。使用 `read_changes` 时，传入 `after=exc.earliest_sequence - 1` 可从最早保留的事件读起。使用 `deliver_changes` 时，显式调用 `workspace.recover_change_cursor(db, expired=exc, resume_from="earliest")` 可回放保留的事件。也可以重建消费端数据后选用 `"latest"`，跳过异常中标明的末条事件及之前的记录。详见[恢复示例](docs/api-upgrade-guide.zh-CN.md#从-sql-回放变更)。

### 请求事务与落盘

初始化、后台落盘和两种持久化模式的写入都使用独立的数据库连接。请避免在请求事务中锁住这些操作要访问的行。

- **调用 `ensure()` / `bootstrap_snapshot()` 之前，先提交 workspace 那一行。** 初始化在库自己的数据库连接上进行：目录、种子文件和 shell 会话在那条连接上插入并提交，之后 workspace 才可用。那条连接看不到你的会话已添加但还没提交的行，这时 `ensure()` 会抛 `iruka_vfs.WorkspaceNotCommittedError`。`ensure()` 写入的内容不会随你的请求回滚而消失；之后再次 `ensure()` 会找到它们，不会重复写入。
- 创建或重建镜像之前，请先提交或回滚对 workspace 行 `metadata_json` 的修改。如果 SQLAlchemy 仍记录着待保存的元数据改动，`ensure(db)`、`bootstrap_snapshot(db)` 和 `refresh(db)` 会抛出 `WorkspaceNotCommittedError`，保留这些改动。
- `refresh(db)` 会从已提交的 SQL 数据重建镜像，包含内置后台模式恢复记录中的改动。使用旧版本或仍有改动只保存在 Redis 的适配器时，刷新前请确认 `flush(db)` 返回 `True`。
- 两种内置持久化模式都需要独立连接。其他配置若共用 SQLite 连接，请在初始化、刷新或落盘前结束宿主写事务。后台落盘和不带参数的 `flush()` 都无法检查请求会话。
- 库独立保存文件改动、默认会话的当前目录和工作区元数据。回滚请求事务时，VFS 已提交的改动会保留。
- 在 PostgreSQL 上，初始化和每次落盘等待其他事务持有的行锁最多 `VFS_CHECKPOINT_DB_LOCK_TIMEOUT_MS`（默认 3000，`0` 表示不限）。超时后，落盘会在 `iruka_vfs.mirror.checkpoint` 记录一条 `checkpoint postponed` 并稍后重试，而不是卡住整个 workspace；`ensure()` 则抛出数据库的锁超时错误。两种情况都说明有请求修改了 workspace 那一行（或对它 `FOR UPDATE`）还没提交。
- 在使用数据库文件的 SQLite 上，请求只要写过东西且没提交，初始化用的连接就会被挡住，直到 SQLite 的 busy timeout：请在 `ensure()` 之前提交。
- 后台模式下，首次写入后 `VFS_CHECKPOINT_DEBOUNCE_SECONDS` 内的改动会合并到同一次落盘。`flush()` 请求立即保存。

### 每次操作的开销

下表使用内存仓储，在同一台机器上测量共 201 个文件、500 KB 的工作区。数值为毫秒中位数，不含 SQL 提交耗时。

| 操作 | 本地内存 | Redis（同机） |
|---|---|---|
| `agent_session` 内 `cat` 一个小文件 | 0.10 | 4.4 |
| `echo … >>` 一个小文件 | 0.16 | 6.7 |
| 在 100 KB 文件里 `edit` | 0.15 | 8.9 |
| 对 200 个文件 `grep -l` | 2.4 | 8.1 |
| `workspace.append`（宿主） | 0.06 | 6.7 |
| `workspace.write` 一个新文件 | 0.11 | 20 |
| `workspace.run`（一条命令，之后一次无内容可存的保存） | 0.12 | 4.5 |

以上是 `guidance="compact"` 的数字；默认的 `"full"` 在 Redis 上每条命令多约 2 毫秒，用来生成目录概览。1001 个文件（2 MB）时，Redis 一列大约是每条命令 15 毫秒，`workspace.run` 也是。

- 本地镜像只更新受影响的路径和目录索引，并增量维护 UTF-8 总字节数。
- Redis 目录读取和目录概览各使用一份快照。内置节点对象在首次访问时创建，自定义节点模型仍逐行调用构造函数。
- 表中耗时使用内存仓储测得。两种持久化模式下，每条命令都要提交 SQL 事务，包括只读命令。后台模式下，`agent_session` 会在多条命令结束后合并落盘。
- `python scripts/bench_operations.py [--store redis --redis-url …] [--files N] [--guidance full]` 可以在你的机器上重现这张表，不需要数据库。
- `python -m benchmarks.agent_tasks --provider … --model …` 衡量一个模型在这个 shell 里干活的表现（通过率、干净通过率、失败命令的类别），可以用自带的 26 道题，也可以用 `--suite mcpmark` 跑 MCPMark 的 40 道文件系统题。见 [docs/model-benchmark.zh-CN.md](docs/model-benchmark.zh-CN.md)。
- `python -m benchmarks.performance` 把这个 shell 和你电脑上的 bash 对比耗时，测它随文件数和线程数的变化，并列出同一条命令在两边表现不同的地方。见 [docs/performance-benchmark.zh-CN.md](docs/performance-benchmark.zh-CN.md)。
- `VFS_REDIS_LOCK_RETRY_SECONDS`（默认 0.01）是锁被别的调用方（通常是落盘）占着时，两次尝试之间的等待时间。

### 死信的落盘

后台落盘连续失败 `VFS_CHECKPOINT_MAX_FAILURES` 次（默认 5，按默认间隔约 4 秒）的 workspace 会进入死信。待保存或待确认的改动留在运行时镜像里，这期间镜像的 Redis 键不设 TTL。之后后台线程每 `VFS_CHECKPOINT_DEAD_LETTER_RETRY_SECONDS`（默认 60 秒）再试一次，成功后它就离开死信列表，所以会自行结束的故障不需要人工处理。设为 `0` 关闭自动重试。

在 PostgreSQL 上，如果落盘失败只是因为被另一个未结束事务的行锁挡住，这次失败不计数：在 `VFS_CHECKPOINT_BLOCKED_GRACE_SECONDS`（默认 600 秒）内每隔几秒重试一次，超过这段时间后的失败才开始计入上限。设为 `0` 则从第一次起就计数。

其他失败按递增的间隔重试（`VFS_CHECKPOINT_RETRY_BASE_SECONDS` 到 `VFS_CHECKPOINT_RETRY_MAX_SECONDS`）并计数。

```python
import iruka_vfs

for entry in iruka_vfs.list_dead_letter_workspaces():
    # workspace_id, tenant_id, scope_key, failure_count, reason, error_type, error_message, dead_lettered_at
    result = iruka_vfs.retry_dead_letter_workspace(entry["workspace_id"], tenant_id=entry["tenant_id"], scope_key=entry["scope_key"])
    # {"flushed": True, ...} 或 {"flushed": False, "error_type": ..., "error_message": ...}
```

`retry_dead_letter_workspace` 在调用线程里落盘。成功后 workspace 离开死信列表，后台落盘恢复；失败则继续留在列表里，并记录新的错误。对不在死信里的 workspace 调用会抛 `LookupError`。对 handle 调用 `workspace.flush()` 效果相同。`workspace.close(db)` 成功后会移除死信记录。

### Redis 写入与 workspace 锁

- 镜像通过一次 `MULTI`/`EXEC` 写入 Redis，进程崩溃或连接中断不会留下写了一半的镜像。
- Redis 里的 workspace 锁在 `VFS_REDIS_LOCK_TIMEOUT_SECONDS`（默认 30）后过期，崩溃的进程不会永久卡住一个 workspace。调用方最多等待 `VFS_REDIS_LOCK_WAIT_SECONDS`（默认 5）。
- 写入方直到 Redis 执行 `EXEC` 时都需要持有工作区锁。租约过期后，旧进程无法覆盖新持有者的镜像。失去锁时可能抛出 `iruka_vfs.mirror.mutation.WorkspaceLockLostError`。两种持久化模式下若遇到 `WorkspaceDurabilityError`，重试前都要先检查 `committed`。

### 后台落盘中断后的恢复

内置持久化配置下，每次后台模式的写入都会更新该工作区在 `virtual_background_writes` 中的待落盘改动。每一批落盘都会在同一事务中写入文件并更新剩余改动，最后一批会删除恢复记录。后台线程如果在 SQL 提交后退出，下次落盘会根据 SQL 回执复用已分配的节点 ID。

Redis 被清空或回退到旧快照后，重新连接原数据库，调用 `workspace.ensure(db)` 或读取工作区。库会将 SQL 恢复记录中的改动合并到已落盘的目录树。需要文件、历史和 Agent 表全部更新时，请检查 `workspace.flush(db)` 是否返回 `True`。落盘失败可以排除故障后重试落盘，重复执行原命令可能造成重复写入。

单靠回执无法还原文件内容。旧版和没有 SQL 恢复记录的适配器仍需原镜像才能找回待落盘改动。

可通过 `iruka_vfs.service.snapshot_virtual_fs_cache_metrics()` 观察恢复情况。`checkpoint_recovered` 统计重试时补确认的已提交批次数，`checkpoint_orphan_requeue` 统计后台找回并重新入队的任务数。两个计数器都按进程统计，重新配置依赖时归零。

**统一升级所有写入进程。** 新版能读取旧版 Redis 镜像。旧版进程可能覆盖待确认的批次 ID。切换模式或 Redis 格式之前，请先阅读[升级指南](docs/api-upgrade-guide.zh-CN.md)。

### 多个进程

使用 `persistent` 时，多个进程可以共用 Redis 和数据库。后台模式下各进程的落盘线程共用一个队列。同步模式下各进程直接核对 SQL，不启动后台落盘线程。

- 后台模式下，新进程会根据 SQL 核对 Redis 镜像，按需恢复待落盘改动。
- 多个进程同时初始化同一个新 workspace 时只会建一次：第一个进程持有 workspace 锁构建镜像，其余进程等待（最长 `VFS_BOOTSTRAP_LOCK_WAIT_SECONDS`，默认 120 秒）后直接使用。
- workspace 的行提交之后，它才对其他进程可见。进程在初始化途中崩溃，留下的要么是什么都没有，要么是完整的行；下一次 `ensure()` 从现有内容接着做。
- 落盘需要的行消失时，`flush()` 返回 `False` 并记录 `WorkspaceRowsMissing`。请暂停写入，核对数据库、恢复记录和运行中的镜像后再修复。
- 进程崩溃后，其他 worker 可以从 Redis 接手。落盘逾期超过 `VFS_CHECKPOINT_ORPHAN_SECONDS`（默认 15 秒）时，worker 会将 workspace 放回队列。设为 `0` 可关闭这项检查。
- 解释器正常退出时，后台线程最多有 `VFS_CHECKPOINT_EXIT_WAIT_SECONDS`（默认 5 秒）写完手头的落盘，不会把 workspace 锁留到过期。被强杀的进程做不到这一点，它的锁要等 `VFS_REDIS_LOCK_TIMEOUT_SECONDS` 过期。
- 如果 worker 只负责保存其他进程的改动，新建 handle 后使用 `workspace.flush(db)`。库通过 `db` 确定目标数据库，再用自己的连接写入。
- 同一个 workspace 上的调用可以同时来自多个线程或进程，它们依次拿 workspace 锁。库不替你做的是合并意图：两个 agent 都用 `>|` 重写同一个文件时，留下的是后写的内容（先写的在文件历史里）；`edit` 和 `patch` 在找不到预期的原文时会失败。

### 多个数据库

一个进程可以用同一个 Redis 接多个数据库。落盘和命令日志会写入 handle 绑定的数据库。通常按 URL 区分数据库，内存 SQLite 则按 SQLAlchemy engine 实例区分。使用内存仓储时，裸 `sqlite://` 仍是共享占位符，方便多个 worker 共用 Redis 镜像。

## 宿主文件 API

除了 `workspace.run(...)` 以外，宿主也可以直接通过 Python API 管理虚拟 workspace 内的文件。

- `build_workspace_seed(..., workspace_files={path: content, ...})`
- `workspace.write(db, path, content, overwrite=True)`
- `workspace.append(db, path, content)`
- `workspace.edit(db, path, old_text, new_text, replace_all=False)`
- `workspace.read_file(db, path)`
- `workspace.read_directory(db, path, recursive=True)`
- `workspace.file_tree(db, path="/workspace")`

规则：

- 相对路径会自动挂到 `/workspace` 下
- 写文件时会自动创建父目录
- 路径必须位于 `/workspace` 之内
- `write(...)` 创建文件或整体替换内容，返回 `{operation, path, version, created, bytes_written}`
- `edit(...)` 默认要求 `old_text` 恰好匹配一次，传 `replace_all=True` 才替换全部，返回 `{operation, path, version, replacements}`
- `read_directory(...)` 从同一份快照中读取文件，返回按路径排序的 `{virtual_path: content}` 映射
- `file_tree(...)` 返回嵌套的 `{path, name, type, children}` 节点，目录排在文件前
- 以上每一个都可以随时调用，agent 正在执行命令时也可以

覆盖确认规则：

- `workspace.write(...)` 默认覆盖已有文件；传 `overwrite=False` 时改为抛 `FileExistsError`，文件保持不变
- shell redirect `>` 在目标文件已存在时也会失败，并返回结构化冲突 payload
- shell redirect `>|` 才表示显式允许覆盖

## Workspace 生命周期

一个虚拟 workspace 是一棵文件树。可以由一个 agent 独占，也可以由多个 agent 共用，每个 agent 用自己的 `agent=` 名字；它们的命令逐条生效。

推荐约束：

- 多个 agent 共用一个 workspace 时：每个 agent 用自己的 `agent` 名字，每个线程用自己的数据库会话
- 用同一个名字（或都不传名字）的调用方共用一个当前目录：如果它们用 `cd` 和相对路径，就不要并发执行
- 数据库 `Session` 按请求创建和传入，不要长期保存在 workspace 对象里
- 同一个 workspace handle 的持久层目标应保持稳定；首次使用后不要再切换到另一套数据库
- 后台模式下，在回合结束或需要确认落盘时检查 `workspace.flush()` 的返回值
- workspace 生命周期结束时调用 `workspace.close(db)`，释放它占用的运行时状态

实践上，最安全的方式是让 workspace 对象只保存标识信息和 seed 配置，而每次命令执行都使用当前请求的 DB session。

各版本的变化以及升级时需要检查的事项见 [CHANGELOG.zh-CN.md](CHANGELOG.zh-CN.md)。

## 本地安装

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e .
```

## Demo 与测试

在仓库根目录执行：

```bash
python examples/standalone_sqlite_demo.py
```

这个 demo 使用：

- 本地 SQLite
- 示例 SQLAlchemy 模型
- 内存版 fake Redis

它会创建一个 workspace，注入初始文件，执行 `cat` 和 `edit`，然后 flush。

测试：

```bash
pip install -e ".[dev]"
python -m pytest -q
```

单元测试无需外部服务。设置以下两个地址后即可一并运行 PostgreSQL、Redis 和进程崩溃恢复测试。

```bash
export VFS_TEST_DATABASE_URL=postgresql+psycopg://user:pass@localhost:5432/db
export VFS_TEST_REDIS_URL=redis://localhost:6379/0
python -m pytest -q
```

集成测试使用独立的数据库 schema 或 Redis 键命名空间，结束后清理。只设置 `VFS_TEST_REDIS_URL` 时，进程崩溃测试会使用 SQLite。

更完整的页面 demo：

```bash
python examples/vfs_web_demo.py --host 127.0.0.1 --port 8765
```

页面支持切换：

- `persistent`
- `ephemeral-local`
- `ephemeral-redis`
