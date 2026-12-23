# API 升级指南

[English](./api-upgrade-guide.md)

本文说明如何把宿主集成迁移到收敛后的 `VirtualWorkspace` API。`write_file`、`tree`、`access_mode`、`create_workspace_handle`、`VirtualWorkspaceHandle` 从 0.2.1 起发出 `DeprecationWarning`，已在 `0.3.0` 移除；现在调用会抛 `AttributeError`（导入则是 `ImportError`）。下面的对照表列出各自的替代写法。`enter_agent_mode`、`bash`、`enter_host_mode` 没有弃用，它们作为显式层保留，用于跨多个请求的 agent 回合。

## 访问模式已移除（未发布）

workspace 不再有 `host` / `agent` 模式。命令和宿主写入可以随时调用，也可以来自多个线程或进程；每一次都在 workspace 锁内执行。

| 以前 | 现在 |
|---|---|
| `bash` 之前先 `enter_agent_mode(db)` | 不需要；这个调用仍然可用，会发出 `DeprecationWarning`，并且保存（除非 `flush=False`） |
| 回合结束时 `enter_host_mode(db)` | `workspace.flush()`；旧调用会发出警告并保存 |
| agent 工作期间 `write` / `edit` 抛 `PermissionError` | 正常执行，排在两条命令之间 |
| `host` 模式下 `bash` 抛 `PermissionError` | 正常执行 |
| `get_workspace_access_mode` / `set_workspace_access_mode` | 已弃用；前者恒返回 `"host"`，后者只做保存 |
| `metadata_json["virtual_access_mode"]` | 不再写入；旧值在下一次 `ensure` 时移除 |

依赖旧行为的宿主需要注意：

- `run` 和 `agent_session` 只在结束时保存一次。以前在 agent 开始之前也会保存一次，所以第一条命令执行时宿主的写入已经在数据库里；现在要等调用或代码块结束，或者显式 `flush()`。
- 以前 agent 回合期间的宿主写入会被拒绝。如果你的流程靠这次拒绝来挡住宿主，现在需要自己把这些调用串行化。
- 多个 agent 可以共用一个 workspace：给 `run`、`bash`、`agent_session` 传 `agent="名字"`，每个名字有自己的当前目录和任务引导。不传名字的调用和以前一样共用一个。

## 初始化在自己的连接上提交（未发布）

`ensure()` 和 `bootstrap_snapshot()` 不再通过你传入的会话插入 workspace 的行。它们在库自己的连接上写入并提交，提交之后才发布 workspace。

| 以前 | 现在 |
|---|---|
| 添加 workspace 行，`ensure(db)`，然后 `db.commit()` | 添加 workspace 行，`db.commit()`，然后 `ensure(db)` |
| 初始化随请求一起回滚 | 初始化保留；下一次 `ensure()` 会找到它，不重复写入 |
| 请求提交之前 `flush()` 返回 `False` | `ensure()` 之后 `flush()` 立即可用 |
| 初始化被回滚丢掉的行，会按运行中的 workspace 重新写入 | 不会再发生；之后才消失的行按错误处理（见下） |

- workspace 行没提交时，`ensure()` 抛 `iruka_vfs.WorkspaceNotCommittedError`。workspace 行在请求开始之前就已存在的宿主不需要改动。
- 创建 workspace 行和初始化 workspace 不再是同一个事务。如果请求在 `ensure()` 之后失败，目录和种子文件会留在数据库里，挂在已提交的 workspace 行下。
- 绑定在单条连接上的会话（把一切包进一个外层事务的测试夹具）不再和库共用这条连接：workspace 行必须真正提交。
- `VFS_SETUP_COMMIT_GRACE_SECONDS`、`VFS_PROCESS_HEARTBEAT_SECONDS`、`VFS_COMMAND_LOG_RETRY_SECONDS` 连同它们配置的等待一起移除。自定义仓储上的 `restore_nodes` / `restore_session` 不再被调用。
- 如果运行中的 workspace 背后的行不见了，`flush()` 返回 `False`，落盘记录一条 ERROR（错误信息里是 `WorkspaceRowsMissing`），workspace 进入死信。以前在第一次落盘之后遇到这种情况会被报告为保存成功。
- 自定义的 `WorkspaceRepository` 必须能在一个新会话上通过 `get_workspace` 返回该行；`ensure()` 用它确认这一行已经提交。

## 推荐公开路径

```python
from iruka_vfs import build_workspace_seed, create_workspace
```

返回的 handle 上的方法：

- `workspace.ensure(db, *, include_tree=True)`：可选的预热步骤
- `workspace.bootstrap_snapshot(db, *, include_tree=True, chunk_size=1000)`：与 `ensure` 结果相同，全新 workspace 按批插入
- `workspace.run(db, raw_cmd)`
- `workspace.agent_session(db)`：上下文管理器，给出带 `run(raw_cmd, *, db=None)` 的 shell 对象
- `workspace.write(db, path, content, *, overwrite=True)`
- `workspace.append(db, path, content)`
- `workspace.edit(db, path, old_text, new_text, *, replace_all=False)`
- `workspace.read_file(db, path)`
- `workspace.read_directory(db, path, *, recursive=True)`
- `workspace.file_tree(db, path="/workspace")`
- `workspace.refresh(db)`
- `workspace.flush()`
- `workspace.close(db)`
- `workspace.history(db, path, *, include_content=False)` / `workspace.restore(db, path, version)`
- `workspace.on_change(callback)` —— 返回一个用于停止通知的函数

## 新旧对照

| 旧 API（除另有说明外，已在 0.3.0 移除） | 新 API | 说明 |
|---|---|---|
| `iruka_vfs.create_workspace_handle(...)` | `iruka_vfs.create_workspace(...)` | 参数相同 |
| `iruka_vfs.VirtualWorkspaceHandle` | `iruka_vfs.VirtualWorkspace` | 同一个类 |
| `workspace.enter_agent_mode(db); workspace.bash(db, cmd); workspace.enter_host_mode(db)` | 单条命令用 `workspace.run(db, cmd)`，多条命令用 `with workspace.agent_session(db) as shell:`，或者每条命令 `bash`、结束时 `flush()` | 返回 payload 相同。两个 `enter_*` 调用已弃用，只做保存 |
| `workspace.write_file(db, path, content, overwrite=True)` | `workspace.write(db, path, content)` | 返回 payload 不同，见下文 |
| `workspace.write_file(db, path, content)` 后检查 `conflict` | `workspace.write(db, path, content, overwrite=False)` | 改为抛 `FileExistsError`，不再返回冲突 payload |
| `workspace.access_mode(db)` | 删除 | 已经没有模式 |
| `workspace.tree(db)` | `workspace.file_tree(db)` 或 `workspace.ensure(db, include_tree=True)["tree"]` | `file_tree` 返回结构化数据，`ensure` 返回渲染好的文本 |

## 需要核对的行为差异

### `run` 与 `bash`

`bash` 执行命令，不保存。`run` 执行命令后保存（`flush`），命令抛异常时也一样。

如果这次保存抛异常：

- 命令本身也失败：抛出命令的异常，保存失败的信息通过 `add_note` 附加在上面
- 命令成功：抛出保存的异常

暂时没能完成的保存（`flush()` 返回 `False`）不抛异常，由后台落盘重试。

两种情况都会记录一条 `saving the workspace after <action> failed` 日志，包含 `workspace_id`、`tenant_id`、`action_name` 和异常类型。

### `agent_session`

```python
with workspace.agent_session(db) as shell:
    shell.run("cat /workspace/files/a.md")
    shell.run("edit /workspace/files/a.md --find x --replace y")
```

代码块结束时保存一次，出错时的规则与 `run` 相同。块内的命令之间不保存。`shell.run(cmd, db=other_session)` 可以让某条命令使用另一个 DB 会话。代码块结束后再调用 shell 会抛 `RuntimeError`。

块内可以调用 `workspace.run`、`workspace.write`、`workspace.edit`，也可以打开别的会话；它们各自排在两条命令之间执行。

`with` 块无法跨请求保持打开。如果一个 agent 回合跨越多个请求，每条命令调用 `bash(db, cmd)`，结束时调用 `flush()`。

同一个 workspace 上的调用逐条生效。传相同 `agent` 名字（或都不传）的调用方还共用一个当前目录；并发的 agent 请用不同的名字。

### `write` 与 `write_file`

`write_file(..., overwrite=False)` 在文件已存在时返回冲突 payload。`write` 默认整体替换文件，返回：

```python
{"operation": "tool_write", "path": str, "version": int, "created": bool, "bytes_written": int}
```

传 `overwrite=False` 时，文件已存在会抛 `FileExistsError`，文件保持不变。

### `edit`

```python
{"operation": "tool_edit", "path": str, "version": int, "replacements": int}
```

`old_text` 默认必须恰好匹配一次，传 `replace_all=True` 才替换全部。文件不存在抛 `FileNotFoundError`；没有匹配或匹配多处抛 `ValueError`。

### `append`

```python
{"operation": "host_append", "path": str, "version": int, "created": bool, "bytes_appended": int}
```

`append` 把文本追加到文件末尾，文件及其父目录不存在时会创建。读取、拼接、写回在 workspace 锁内完成：它会等正在执行的命令结束，多个线程并发追加的内容都会落下。路径在 `/workspace` 之外抛 `PermissionError`，目标是目录抛 `IsADirectoryError`。

`/workspace` 下的任意路径都可以追加，包括 agent 正在编辑的文件。没有哪个路径是宿主专属的：宿主追加的文件 agent 仍然可以编辑或删除。

### `close`

```python
{"operation": "close", "workspace_id": int, "released": bool, "purged": {"nodes": int, "sessions": int, "command_logs": int} | None}
```

`close` 释放进程和状态存储为这个 workspace 持有的内容。`released` 表示是否存在运行时镜像。`purged` 在持久化仓储下是 `None`，在内存仓储下是各类数据被清掉的数量。

- 持久化仓储：先 flush 未落盘的改动。flush 失败时 `close` 抛 `RuntimeError`，运行时状态保留。
- 内存仓储：不 flush，直接丢弃 workspace 的节点、session 和命令日志。之后用同一个 workspace id 新建 handle 会从 seed 重新开始。
- close 之后，handle 上除 `flush` 和 `close` 以外的方法都会抛 `RuntimeError`。要重新打开持久化的 workspace，新建一个 handle。

`write` 和 `tool_write` 返回的 `bytes_written` 现在是 UTF-8 字节数，之前是字符数。

### 读取

`read_file`、`read_directory`、`file_tree` 可以随时调用。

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

### 请求事务与落盘（0.2）

- （在 0.3.0 之后的那个版本之前，`ensure()` / `bootstrap_snapshot()` 之后必须提交请求会话，因为初始化是通过它写入的。现在初始化在自己的连接上提交，改为要求调用之前先提交 workspace 行：见靠近开头的那一节。）
- （访问模式存在到 0.3.0 之后的那个版本为止。）切换访问模式不再通过请求会话写 workspace 行。在默认的 `sessionmaker`（`autoflush=True`）下，那次写入会变成请求事务里的一个行锁，随后落盘和请求互相等待。现在访问模式和其他变更一样由落盘持久化。如果你直接从数据库读 `metadata_json["virtual_access_mode"]`，它在 `flush()` 之后才是最新的。
- 写入后的落盘排在 0.2 秒之后（`VFS_CHECKPOINT_DEBOUNCE_SECONDS`），不再立即执行。依赖"几毫秒内后台就存好"的代码应调用 `flush()`。

### 安装

`redis` 不再随包一起安装。使用 `persistent` 或 `ephemeral-redis` 模式的环境现在需要显式安装：`pip install "iruka-vfs[redis]"`。没装时这两种模式会抛出指明该安装项的 `RuntimeError`；`ephemeral-local` 不需要额外安装。`postgres` 安装项会装上 psycopg 3。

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
- `restore` 把旧内容作为一个新版本写回去，所以恢复操作本身也能撤回。恢复当前版本不产生变化；版本不存在时抛 `LookupError`。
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

### 死信的落盘

后台落盘连续失败 `VFS_CHECKPOINT_MAX_FAILURES` 次（默认 5，按默认间隔约 4 秒）的 workspace 会进入死信：它的修改留在运行时镜像里，没有写进仓储，这期间它的 Redis 键不会过期。之后后台线程每 `VFS_CHECKPOINT_DEAD_LETTER_RETRY_SECONDS`（默认 60 秒）再试一次，成功后它就离开死信列表，所以会自行结束的故障不需要人工处理。设为 `0` 关闭自动重试。

在 PostgreSQL 上，如果落盘失败只是因为被另一个未结束事务的行锁挡住，这次失败不计数：在 `VFS_CHECKPOINT_BLOCKED_GRACE_SECONDS`（默认 600 秒）内每隔几秒重试一次，超过这段时间后的失败才开始计入上限。设为 `0` 则从第一次起就计数。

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

### 多个数据库

一个进程可以用同一个 Redis 接多个数据库。落盘和命令日志会写进打开该 workspace 时所用的数据库。数据库按 URL 区分，URL 相同的两个 engine 视为同一个数据库。

### 会改变可观察行为的修复

- 使用 Redis 存储时，`workspace.flush()` 可能按错误的 scope 查找镜像，找不到就直接返回 `True` 而什么都没写。现在它从索引指向的键加载镜像。
- 落盘插入了新文件或目录之后，workspace 会一直保持“脏”状态，后台线程会不停地把它重新入队。现在脏标记会被清掉。
- `write` 和 `edit` 全程持有 workspace 锁。后台落盘不会再插到需要创建父目录的 `write` 的两步之间（之前可能报 `invalid virtual parent`）。
- `configure_vfs_dependencies` 现在会让上一套配置的后台线程退出。
- 一个进程接两个数据库时，第二个库的 workspace 的落盘和命令日志之前会写进第一个库。现在写进各自的数据库。
- 写不进去的命令日志仍然会被丢弃，但现在会在 `iruka_vfs.service_ops.state` 上记一条 WARNING。

这些限额会改变已有宿主看到的行为：原来能成功的超过 8 MiB 的写入现在会失败，超过 100000 字符的输出会被截断，目录概览最多 80 行，嵌套重复的搜索模式会被拒绝，超过 10000 个节点或 64 MiB 内容的 workspace 不能再增长。把对应变量设为 `0` 可以恢复原来的行为。

## Shell 新增能力

- `sed -n 'START,ENDp' <file>` 打印闭区间行范围。不支持其他 `sed` 形式。
- `tail [-n <count>] [file...]` 打印末尾若干行，选项与 `head` 相同。
- 退出码非零的命令会在 `iruka_vfs.integrations.agent.shell` logger 上以 `ERROR` 级别记录，包含命令、退出码、workspace、session、cwd 和 stderr。

## 自定义仓储

`WorkspaceRepository` 可以提供 `purge_workspace(db, *, workspace_id, tenant_key)`。只有内存仓储实现了它；`close` 把没有这个方法的仓储当作持久化仓储，改为 flush 而不是清除。

`NodeRepository` 新增 `bulk_create_nodes(db, *, tenant_key, workspace_id, payloads)`。内置的 SQLAlchemy、PostgreSQL 和内存仓储都已实现。宿主自带的仓储没有这个方法也能工作：`bootstrap_snapshot` 会退回到逐个调用 `create_node`。

`NodeRepository` 可以提供 `delete_nodes(db, *, tenant_key, workspace_id, node_ids)`：删除这些 id 对应的行，给出的顺序保证目录排在它里面的内容之后；没有对应行的 id 忽略。保存流程用它删除上次保存以来被移除的文件和目录。内置仓储已实现。没有这个方法时，逐个用 `get_node` 取出行再通过会话删除（`db.delete`），这要求是 SQLAlchemy 会话。

`NodeRepository` 的 `restore_nodes` 和 `SessionRepository` 的 `restore_session` 在 0.2.2 到 0.3.0 之间是可选方法，现在不再被调用：workspace 只在它的行提交之后才发布，没有需要重新写入的情况。
