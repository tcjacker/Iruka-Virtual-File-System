# 变更日志

## 未发布

### 变更

- `enter_host_mode`（以及 `run` / `agent_session` 结束时切回 `host`）现在先切换、后落盘，一次落盘同时保存 agent 的修改和模式，之后镜像里没有未保存的内容。进入 agent 模式仍然是先落盘再切换。
- 在 PostgreSQL 上，被另一个未结束的事务挡住的落盘（初始化还没提交、请求持有行锁）在 `VFS_CHECKPOINT_BLOCKED_GRACE_SECONDS`（默认 600，设为 `0` 恢复原来的行为）内重试而不计入死信次数。此前宿主在 `ensure()` 之后超过约 8 秒才提交，workspace 就会进入死信。

### 性能

- 使用 Redis 存储时，查询访问模式、镜像是否存在、是否有未保存的修改，只读一个很小的元数据键，不再读取整个 workspace；没有东西要保存的落盘什么都不做；一次修改不再在取锁前后各加载一遍 workspace。
- 使用 Redis 存储且为默认的 `guidance="full"` 时，每条命令结果附带的目录概览和路径提示原先每列出一个文件就加载一遍整个 workspace，现在只加载一次。
- 在 201 个文件、500 KB 的 workspace 上（Redis，中位数）：完整引导下 `cat` 从 142 毫秒降到 7 毫秒，精简引导下从 9 降到 4.4；`workspace.run` 完整引导下从 262 降到 30，精简引导下从 94 降到 27；`workspace.append` 从 16 降到 7。1001 个文件（2 MB）时：`cat` 从 39 降到 15，`workspace.run` 从 279 降到 65。

### 新增

- `scripts/bench_operations.py` 对本地或 Redis 存储测量常用操作的耗时，不需要数据库。
- 状态存储新增 `peek_workspace`（`WorkspacePeek`：ref、元数据、是否有未保存修改）。宿主自己提供的存储如果没有这个方法，会退回到 `get_workspace_mirror`，照常工作。

## 0.2.0

### 从 0.1.0 升级

- **需要显式安装 Redis 客户端。** `redis` 现在是可选依赖。使用 `persistent` 或 `ephemeral-redis` 模式的环境需要 `pip install "iruka-vfs[redis]"`；没装时这两种模式会抛出指明该安装项的 `RuntimeError`。`postgres` 安装项会装上 psycopg 3。
- **`ensure()` / `bootstrap_snapshot()` 之后、执行第一条命令之前，请提交请求会话。** 见 README 的"请求事务与落盘"。
- **各项限制默认开启**：单文件 8 MiB，每个 workspace 10000 个节点、64 MiB，命令输出和目录概览有上限。超限的写入在宿主接口抛 `WorkspaceLimitError`，在 shell 命令里以退出码 1 结束。全部可用 `VFS_*` 环境变量调整。
- **访问模式由落盘持久化**，不再通过请求会话写入。直接从数据库读 `metadata_json["virtual_access_mode"]` 时，它在 `flush()` 之后才是最新的。
- **写入在 0.2 秒后落盘**，不再立即执行（`VFS_CHECKPOINT_DEBOUNCE_SECONDS`）。需要立刻存好的地方请调用 `flush()`。
- **空闲的 Redis 镜像会过期**：没有未保存变更的镜像 7 天后过期（`VFS_REDIS_MIRROR_TTL_SECONDS`，`0` 表示永不），下次使用时从仓储重建。
- `access_mode`、`write_file`、`tree`、`create_workspace_handle`、`VirtualWorkspaceHandle` 已弃用，将在 0.3 移除。

### 新增

- 收敛的 workspace 接口：`run`、`agent_session`、`write`、`edit`、`append`、`read_file`、`read_directory`、`file_tree`、`bootstrap_snapshot`、`refresh`、`flush`、`close`。
- `workspace.append`（agent 运行期间持续追加）、`workspace.close`（收尾清理）和 `tail` 命令。
- 文件历史与恢复：`workspace.history`、`workspace.restore`。
- 变更通知：`workspace.on_change`、`iruka_vfs.add_change_listener`，以及 Redis pub/sub 频道（`iruka_vfs.workspace_changes_channel()`）。
- 死信接口：`iruka_vfs.list_dead_letter_workspaces`、`iruka_vfs.retry_dead_letter_workspace`。
- `guidance="compact"` 返回更小的命令结果；失败的命令以 ERROR 级别记录日志。
- 同一进程连接多个数据库：落盘和命令日志写入各 workspace 所属的数据库。
- CI 覆盖 Python 3.11 到 3.13，并有 PostgreSQL 与 Redis 集成任务。

### 修复

- 在 PostgreSQL 上，请求和落盘可能永久互相等待：请求持有 workspace 行的行锁（每次模式切换都会写这一行，并被 `autoflush` 刷出）并等待 workspace 锁，而落盘持有 workspace 锁并等待这一行。现在模式切换不再通过请求会话写库，落盘等待行锁超过 `VFS_CHECKPOINT_DB_LOCK_TIMEOUT_MS` 后会放弃并重试。
- 使用 Redis 存储时，`flush()` 可能什么都没保存就返回 `True`。
- 镜像以原子方式写入 Redis，每次写入前给 workspace 锁续期；锁过期后的写入会被拒绝（`WorkspaceLockLostError`），而不是覆盖其他调用方。
- 新建后已落盘的节点在脏集合里一直保留临时 id。
- 宿主写入的两个步骤之间发生落盘时，可能报 `invalid virtual parent`。
- 再次调用 `configure_vfs_dependencies` 后，之前的后台线程仍在运行，命令日志线程还在用旧的仓储写入。
- 节点成为自己的祖先时，路径查找会在持有 workspace 锁的情况下死循环；现在抛出 `WorkspaceTreeCorruptError`。
- 写不进去的命令日志曾被静默丢弃，现在以 WARNING 级别报告。

### 性能

- 使用 Redis 存储时，持有 workspace 锁期间的读取复用已加载的镜像。在 201 个文件、500 KB 的 workspace 上：对 200 个文件 `grep -l` 从 785 毫秒降到 15 毫秒，`cat` 从 24 降到 9，`workspace.append` 从 162 降到 16，`workspace.run` 从 385 降到 94。
- 一阵连续写入只落盘一次而不是每次写入各一次；等待 Redis 锁的调用方每 10 毫秒重试一次，而不是每 100 毫秒。

### 杂项

- 不再使用 `datetime.utcnow()`（此前每次测试约产生 1900 条弃用警告）。
