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
5. 在明确的持久化边界调用 `workspace.flush()`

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
6. 在 turn 结束或明确持久化边界调用 `workspace.flush()`

`run` 执行命令并保存 workspace。偶尔跑一条命令这样没问题。一个 agent 回合要跑很多条命令时，用会话，整批结束时只保存一次：

```python
with workspace.agent_session(db) as shell:
    shell.run("cat /workspace/files/document_123.md")
    shell.run("edit /workspace/files/document_123.md --find foo --replace bar")
# 到这里已保存，代码块抛异常时也一样
```

如果一个 agent 回合跨越多个请求或多个 DB session，无法用一个 `with` 块包住，就每条命令调用 `workspace.bash(db, "...")`（它不保存），回合结束时调用 `workspace.flush()`。见 [docs/api-upgrade-guide.zh-CN.md](docs/api-upgrade-guide.zh-CN.md)。

多个 agent 可以共用一个 workspace。给每个 agent 一个名字，它就有自己的当前目录和任务引导，文件是同一份：

```python
workspace.run(db, "cd drafts && ls", agent="writer")
workspace.run(db, "grep -rn TODO .", agent="reviewer")      # 仍在 /workspace
with workspace.agent_session(db, agent="writer") as shell:  # 回到 /workspace/drafts
    shell.run("cat outline.md")
```

所有 agent 的命令和宿主的写入都在 workspace 锁下逐条执行，先到先执行；多个线程或进程可以同时调用。访问模式已经不存在：`enter_agent_mode` / `enter_host_mode` 只会发出弃用警告并保存。

对 host 路径来说，`workspace.ensure(db)` 也会顺带初始化 `workspace.flush()` 所需的 checkpoint 持久化前置条件。正常先执行一次 `ensure(db)` 后，宿主不需要再手工初始化 checkpoint worker 状态。

虚拟 shell 现在还提供内置 `help` 命令。如果 agent 运行时忘记支持哪些能力，可以直接执行 `workspace.run(db, "help")`，读取返回的 `stdout` 或 `artifacts["supported_commands"]`。每次 bash 返回里也会带上 `workspace_outline`、`workspace_bootstrap`、`unique_filename_index`、`path_shortcuts` 和 `discovery_hint` 用于路径发现；同时还会带上 `task_guidance`、`verification_hint`、`modified_paths` 用于长链路任务的收尾核对。解析失败时还会暴露结构化的 `artifacts["parse_error"]`，其中也包含不支持的多 heredoc 写入链的改写模板。

推荐给 agent 注入的最小 prompt：

```text
你当前处在虚拟 workspace 中，不是完整操作系统 shell。

只能通过 workspace.run(db, "...") 使用这些命令：
pwd, cd, ls, cat, nl, find, rg, grep, status, verify, wc, mkdir, touch, cp [-r], mv, rm [-r] [-f], rmdir, head, tail, sort, uniq, cut, tr, sed, awk（计算和打印；程序内不能读写文件、执行命令或自定义函数）, diff, tee, basename, dirname, edit, patch, tree, xargs, echo, printf, true, false, test, help
需要查看类型/大小/版本号/修改时间时，使用 `ls -l`。
知道文件名但不知道具体路径时，先用 `find /workspace -name 文件名`。
路径未知时，推荐顺序是：`find /workspace -name 文件名` -> `cat` -> `edit` / `patch`。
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
- 不要生成真实 shell 扩展语法：通用 `||`、<、<<<、1>、通用 `2>`、&>、$(...)、`...`

多文件任务结束前：
- 可以先执行 `status`
- 看一下 `task_guidance["verification"]["pending_verification_paths"]`
- 或直接执行 `verify`
- 按 `suggested_readback` 再 `cat` 一次核对
- 最终回答时优先复用 `modified_paths` 或 `task_guidance["verification"]["changed_paths"]`

如果不确定支持什么，先执行：help
```

核心调用链如下：

```text
create_workspace(...)
  -> sdk.workspace_factory.create_workspace(...)
  -> VirtualWorkspace

VirtualWorkspace.run(...)
  -> service.run_virtual_bash(...)
  -> integrations.agent.shell.run_virtual_bash(...)
  -> mirror.mutation.execute_workspace_mirror_transaction(...)
  -> runtime.executor.run_command_chain(...)
  -> VirtualWorkspace.flush(db)

VirtualWorkspace.flush(db=None)
  -> service.flush_workspace(...)
  -> service_ops.file_api.flush_workspace(...)
  -> mirror.serialization.peek_workspace(...)        # 没有未保存的修改：到此返回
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
workspace.flush()
```

这个 facade 是轻量对象。它可以跨 turn 复用，也可以被多个线程同时调用（每个线程用自己的数据库会话）。

在 Redis profile 下，Redis 是运行态唯一事实来源。进程内 mirror 对象只是在单次事务或单条命令链期间使用的短生命周期工作对象。
### 持续写入与销毁

agent 工作期间宿主可以写入：`write`、`edit`、`append` 各自在 workspace 锁内执行，不会和正在执行的命令交错。`append` 专门用来持续往文件里追加，因为它把读取、拼接、写回放在一步里完成。

```python
with workspace.agent_session(db) as shell:
    workspace.append(db, "/workspace/meeting/transcript.md", "[00:41] Dana: 周五发布\n")
    shell.run("tail -n 20 /workspace/meeting/transcript.md")
```

读取、拼接、写回在 workspace 锁内完成，所以追加不会和正在执行的命令交错，并发追加也不会丢内容。`append` 接受 `/workspace` 下的任意路径，文件和父目录不存在时会创建。

`workspace.close(db)` 结束 workspace 在本进程内的生命周期：从状态存储里移除运行时镜像，并清掉引用它的缓存。使用持久化仓储时会先 flush，flush 失败则抛异常且不释放任何东西。使用内存仓储（`ephemeral-local`、`ephemeral-redis`）时会连同节点、session、命令日志一起丢弃，因为没有别的途径会释放它们。close 之后这个 handle 不能再用。

内存命令日志只保留最新的 `VFS_IN_MEMORY_COMMAND_LOG_MAX` 条（默认 2000）。

在 host 路径上，一次成功的 `ensure(db)` 也会为后续 `workspace.flush()` 准备好 checkpoint 持久化路径。
同一个 workspace handle 还会在第一次看到真实持久层目标后绑定这份目标；首次成功 `ensure/read/write/run` 之后，不应再把这个 handle 切到另一套数据库。

## 限额与返回值大小

每条命令的返回值都带着目录概览和路径提示。它们帮助 agent 找文件，但每次调用都要花 token。有两个控制手段：

- 在 `workspace.run(...)`、`workspace.agent_session(...)`、`shell.run(...)`、`workspace.bash(...)` 上传 `guidance="compact"`，返回值里就不带目录概览和路径提示，只保留 `stdout`、`stderr`、`exit_code`、`cwd`、命令自身的 `artifacts`，以及任务跟踪字段（`task_guidance`、`verification_hint`、`modified_paths`）。常见用法是一个回合开头用一次 `"full"`，之后都用 `"compact"`。
- `"full"` 模式下，目录概览最多 `VFS_OUTLINE_MAX_ENTRIES` 行，超出时会注明。

限额都通过环境变量设置，在 import 时读取；设为 `0` 表示关闭该项：

| 变量 | 默认值 | 作用 |
|---|---|---|
| `VFS_MAX_FILE_BYTES` | 8 MiB | 会让文件超过此大小的写入失败。宿主调用抛 `WorkspaceLimitError`（`ValueError` 的子类），shell 命令退出码为 1 |
| `VFS_MAX_WORKSPACE_NODES` | 10000 | workspace 里的文件和目录达到这个数量后，再新建会失败。出错方式和单文件大小限制相同 |
| `VFS_MAX_WORKSPACE_BYTES` | 64 MiB | 会让 workspace 文件内容总量超过此值的写入失败。缩小或不改变大小的写入始终放行。接近上限时，新内容的大小按字符数估算 |
| `VFS_COMMAND_MAX_OUTPUT_CHARS` | 100000 | 返回的 `stdout` / `stderr` 在此处截断，附带说明和 `artifacts["output_truncated"]`。命令内部的管道仍能看到完整文本 |
| `VFS_OUTLINE_MAX_ENTRIES` | 80 | `workspace_outline` 的行数 |
| `VFS_REGEX_MAX_PATTERN_CHARS` | 512 | `rg` / `grep` 模式的最大长度 |
| `VFS_REGEX_REJECT_NESTED_REPEAT` | 开 | 拒绝“重复的分组里再嵌套重复”的模式，例如 `(a+)+`、`(.*a){20}` |
| `VFS_SEARCH_TIME_BUDGET_SECONDS` | 5 | 搜索在行与行之间检查这个时限，超时后以退出码 1 停止 |
| `VFS_FAILURE_LOG_MAX_CHARS` | 300 | 失败命令的 ERROR 日志里，命令和 stderr 的最大长度 |

模式检查是启发式的。它会拒绝一些无害的模式，也拦不住所有慢模式：`(a|aa)+$` 这类分支重叠的模式能通过，而时限无法打断卡在单独一行里的匹配。

后台落盘失败现在会在 `iruka_vfs.mirror.checkpoint` 上记录日志：每次重试一条 WARNING，进入死信时一条 ERROR。

### Redis 键过期

使用 Redis 状态存储时，workspace 的镜像键在 `VFS_REDIS_MIRROR_TTL_SECONDS`（默认 7 天）内没有写入就会过期。没有调用 `close` 的 workspace 不会一直占着 Redis 内存。

- 只有干净的镜像会过期。workspace 里还有未落盘的修改时，它的键不带 TTL，未保存的内容不会被丢掉。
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

- 任何改变文件内容的写入都会被记录，不论来自 `write`、`edit`、`append` 还是 shell 命令。
- `restore` 把旧内容作为一个新版本写回去，所以恢复操作本身也能撤回。它是宿主写入，模式规则和 `edit` 相同。恢复当前版本不产生变化；版本不存在时抛 `LookupError`。
- 历史是工作记忆，不是归档。它和运行中的 workspace 一起存在状态存储里，不写入仓储。`close` 之后、镜像过期或被重建（`refresh`）之后、以及文件被删除之后，历史就没有了。
- `VFS_FILE_HISTORY_MAX_VERSIONS`（默认 5）是每个文件保留的旧版本数。`VFS_FILE_HISTORY_MAX_CHARS`（默认 2097152）是整个 workspace 的历史上限；超出时先丢最旧的记录，单个版本超过上限则不保留。把前者设为 `0` 可关闭历史。
- 使用 Redis 存储时，历史是每个 workspace 多出来的一个键，每次内容变化都会重写。上限就是用来约束这个开销的。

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

- `kind` 是 `created`、`modified`、`deleted` 或 `moved`；移动时还带 `old_path`。移动或删除目录只报告目录本身，不逐个报告其下的文件。删除时 `version` 为 `None`。
- 事件在变更存好之后才发出，宿主调用和 agent 命令都一样。初始化、读取、以及被拒绝的写入不产生事件。
- 监听函数在做出变更的线程里执行，此时 workspace 仍然持锁。请保持简短，把工作交给队列，不要在里面回调同一个 workspace。监听函数抛出的异常会记录到 `iruka_vfs.change_events`，不影响写入。
- 监听函数只能看到本进程内的变更。使用 Redis 存储时，每次变更还会以 JSON 发布到 pub/sub 频道 `iruka_vfs.workspace_changes_channel()`（`{namespace}:vfs:changes`），其他进程可以用自己的 Redis 客户端订阅。pub/sub 不保证送达：订阅方没连上时会错过事件。设 `VFS_REDIS_PUBLISH_CHANGES=0` 可关闭发布。

### 请求事务与落盘

落盘（checkpoint）用自己的数据库连接写库，后台线程和 `flush()` 都是如此。所以请求会话和落盘不能同时占着同一批行。

- **调用 `ensure()` / `bootstrap_snapshot()` 之前，先提交 workspace 那一行。** 初始化在库自己的数据库连接上进行：目录、种子文件和 shell 会话在那条连接上插入并提交，之后 workspace 才可用。那条连接看不到你的会话已添加但还没提交的行，这时 `ensure()` 会抛 `iruka_vfs.WorkspaceNotCommittedError`。`ensure()` 写入的内容不会随你的请求回滚而消失；之后再次 `ensure()` 会找到它们，不会重复写入。
- 无论初始化时还是之后，库都不通过你的会话写任何东西：文件变更、当前目录、workspace 元数据都由落盘负责持久化。一个执行很多条命令的长请求不需要中途提交。
- 在 PostgreSQL 上，初始化和每次落盘等待其他事务持有的行锁最多 `VFS_CHECKPOINT_DB_LOCK_TIMEOUT_MS`（默认 3000，`0` 表示不限）。超时后，落盘会在 `iruka_vfs.mirror.checkpoint` 记录一条 `checkpoint postponed` 并稍后重试，而不是卡住整个 workspace；`ensure()` 则抛出数据库的锁超时错误。两种情况都说明有请求修改了 workspace 那一行（或对它 `FOR UPDATE`）还没提交。
- 在使用数据库文件的 SQLite 上，请求只要写过东西且没提交，初始化用的连接就会被挡住，直到 SQLite 的 busy timeout：请在 `ensure()` 之前提交。
- 一次写入会把落盘排在 `VFS_CHECKPOINT_DEBOUNCE_SECONDS`（默认 0.2）之后，这个窗口内的后续写入并入同一次落盘。一阵连续写入只落盘一次，持续不断的写入也仍然每 0.2 秒落盘一次。`flush()` 立即落盘。

### 每次操作的开销

在一台机器上、201 个文件共 500 KB 的 workspace 上测得（中位数，毫秒）。只用来看比例，不是承诺。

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

- 使用 Redis 时整个镜像存成一份文档，所以每条命令读取并解码整个 workspace 一次，有变更时再写回。开销随 workspace 的总大小增长，而不是随被改动文件的大小增长。判断有没有未保存的修改，只读一个很小的元数据键。
- `workspace.run` 执行命令并保存；没有东西要保存时，保存什么都不做。要执行多条命令时，`agent_session` 只在结束时保存一次。
- `python scripts/bench_operations.py [--store redis --redis-url …] [--files N] [--guidance full]` 可以在你的机器上重现这张表，不需要数据库。
- `python -m benchmarks.agent_tasks --provider … --model …` 衡量一个模型在这个 shell 里干活的表现（通过率、干净通过率、失败命令的类别），可以用自带的 26 道题，也可以用 `--suite mcpmark` 跑 MCPMark 的 40 道文件系统题。见 [docs/model-benchmark.zh-CN.md](docs/model-benchmark.zh-CN.md)。
- `python -m benchmarks.performance` 把这个 shell 和你电脑上的 bash 对比耗时，测它随文件数和线程数的变化，并列出同一条命令在两边表现不同的地方。见 [docs/performance-benchmark.zh-CN.md](docs/performance-benchmark.zh-CN.md)。
- `VFS_REDIS_LOCK_RETRY_SECONDS`（默认 0.01）是锁被别的调用方（通常是落盘）占着时，两次尝试之间的等待时间。

### 死信的落盘

后台落盘连续失败 `VFS_CHECKPOINT_MAX_FAILURES` 次（默认 5，按默认间隔约 4 秒）的 workspace 会进入死信：它的修改留在运行时镜像里，没有写进仓储，这期间它的 Redis 键不会过期。之后后台线程每 `VFS_CHECKPOINT_DEAD_LETTER_RETRY_SECONDS`（默认 60 秒）再试一次，成功后它就离开死信列表，所以会自行结束的故障不需要人工处理。设为 `0` 关闭自动重试。

在 PostgreSQL 上，如果落盘失败只是因为被另一个未结束事务的行锁挡住，这次失败不计数：在 `VFS_CHECKPOINT_BLOCKED_GRACE_SECONDS`（默认 600 秒）内每隔几秒重试一次，超过这段时间后的失败才开始计入上限。设为 `0` 则从第一次起就计数。

其他失败按递增的间隔重试（`VFS_CHECKPOINT_RETRY_BASE_SECONDS` 到 `VFS_CHECKPOINT_RETRY_MAX_SECONDS`）并计数。

```python
import iruka_vfs

for entry in iruka_vfs.list_dead_letter_workspaces():
    # workspace_id, tenant_id, scope_key, failure_count, reason, error_type, error_message, dead_lettered_at
    result = iruka_vfs.retry_dead_letter_workspace(entry["workspace_id"], tenant_id=entry["tenant_id"], scope_key=entry["scope_key"])
    # {"flushed": True, ...} 或 {"flushed": False, "error_type": ..., "error_message": ...}
```

`retry_dead_letter_workspace` 在调用线程里落盘。成功后 workspace 离开死信列表，后台落盘恢复；失败则继续留在列表里，并记录新的错误。对不在死信里的 workspace 调用会抛 `LookupError`。对 handle 调用 `workspace.flush()` 效果相同，`workspace.close(db)` 会移除死信记录。

### Redis 写入与 workspace 锁

- 镜像通过一次 `MULTI`/`EXEC` 写入 Redis，进程崩溃或连接中断不会留下写了一半的镜像。
- Redis 里的 workspace 锁在 `VFS_REDIS_LOCK_TIMEOUT_SECONDS`（默认 30）后过期，崩溃的进程不会永久卡住一个 workspace。调用方最多等待 `VFS_REDIS_LOCK_WAIT_SECONDS`（默认 5）。
- 每次写入都会给锁续期。如果准备写入时锁已经过期，这次写入会被拒绝并抛 `WorkspaceLockLostError`（`RuntimeError` 的子类，位于 `iruka_vfs.mirror.mutation`），而不是覆盖别的调用方可能已经写入的内容。如果你的业务里单步操作可能超过这个时长，请调大超时。

### 多个进程

多个进程可以共用一个 Redis 和一个数据库（`persistent` 模式）。每个进程有自己的后台落盘线程，它们从同一个队列里取 workspace。

- 进程第一次遇到某个 workspace 时，直接使用 Redis 里正在用的镜像，不会用数据库内容重建它。
- 多个进程同时初始化同一个新 workspace 时只会建一次：第一个进程持有 workspace 锁构建镜像，其余进程等待（最长 `VFS_BOOTSTRAP_LOCK_WAIT_SECONDS`，默认 120 秒）后直接使用。
- workspace 的行提交之后，它才对其他进程可见。进程在初始化途中崩溃，留下的要么是什么都没有，要么是完整的行；下一次 `ensure()` 从现有内容接着做。
- 如果正在使用的 workspace 背后的行消失了（宿主删掉了它们，或者数据库被恢复、切换到一个还没有这些行的副本），不会被报告为已保存：`flush()` 返回 `False`，落盘记录一条指明该 workspace 的 ERROR，随后它进入死信。`refresh()` 按数据库现有内容重建 workspace；`close()` 丢弃它。
- 进程崩溃后，它还没保存的修改由别的进程保存。落盘逾期超过 `VFS_CHECKPOINT_ORPHAN_SECONDS`（默认 15 秒）的 workspace 会被任意一个后台线程放回队列；设为 `0` 关闭这项检查。
- 解释器正常退出时，后台线程最多有 `VFS_CHECKPOINT_EXIT_WAIT_SECONDS`（默认 5 秒）写完手头的落盘，不会把 workspace 锁留到过期。被强杀的进程做不到这一点，它的锁要等 `VFS_REDIS_LOCK_TIMEOUT_SECONDS` 过期。
- `flush()` 通过调用方所在进程自己的数据库连接写入。还没有用该数据库的会话做过任何 workspace 调用的进程需要传入会话：`workspace.flush(db)`。不会通过 `db` 写入任何内容，它只用来确定是哪个数据库。不传时 `flush()` 在这种进程里返回 `False`，并在日志里说明原因。
- 同一个 workspace 上的调用可以同时来自多个线程或进程，它们依次拿 workspace 锁。库不替你做的是合并意图：两个 agent 都用 `>|` 重写同一个文件时，留下的是后写的内容（先写的在文件历史里）；`edit` 和 `patch` 在找不到预期的原文时会失败。

### 多个数据库

一个进程可以用同一个 Redis 接多个数据库。落盘和命令日志会写进打开该 workspace 时所用的数据库。数据库按 URL 区分，URL 相同的两个 engine 视为同一个数据库。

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
- `read_directory(...)` 返回 `{virtual_path: content}` 映射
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
- 在 turn 结束或明确的持久化边界调用 `workspace.flush()`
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

测试套件不需要数据库和 Redis。有两个文件跑在真实服务上，没有设置对应变量时会跳过：

```bash
VFS_TEST_DATABASE_URL=postgresql+psycopg://user:pass@localhost:5432/db python -m pytest tests/test_pgsql_integration.py
VFS_TEST_REDIS_URL=redis://localhost:6379/0 python -m pytest tests/test_redis_integration.py
```

两者都使用临时的 schema 或键命名空间，跑完后清理。CI（`.github/workflows/ci.yml`）在 Python 3.11、3.12、3.13 上运行测试套件，并在 PostgreSQL 16 和 Redis 7 上运行这两个文件。

更完整的页面 demo：

```bash
python examples/vfs_web_demo.py --host 127.0.0.1 --port 8765
```

页面支持切换：

- `persistent`
- `ephemeral-local`
- `ephemeral-redis`
