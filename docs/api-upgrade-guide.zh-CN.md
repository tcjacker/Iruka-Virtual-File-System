# API 升级指南

[English](./api-upgrade-guide.md)

本文说明如何把宿主集成迁移到收敛后的 `VirtualWorkspace` API。`write_file`、`tree`、`access_mode`、`create_workspace_handle`、`VirtualWorkspaceHandle` 从 0.2.1 起发出 `DeprecationWarning`，已在 `0.3.0` 移除；现在调用会抛 `AttributeError`（导入则是 `ImportError`）。下面的对照表列出各自的替代写法。后台模式下，跨请求的 agent 回合请逐条调用 `bash`，结束时调用 `flush()`。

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

- 后台模式下，`run` 和 `agent_session` 在结束时请求落盘。若第一条命令执行前 `virtual_file_nodes` 就需要反映宿主的写入，请提前调用 `workspace.flush()` 并确认返回 `True`。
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

- workspace 行没提交时，`ensure()` 抛 `iruka_vfs.WorkspaceNotCommittedError`。
- 创建或重建镜像之前，请先提交或回滚对 workspace 行 `metadata_json` 的修改。如果 SQLAlchemy 仍记录着待保存的元数据改动，`ensure(db)`、`bootstrap_snapshot(db)` 和 `refresh(db)` 会抛出 `WorkspaceNotCommittedError`，保留这些改动。
- `refresh(db)` 会从已提交的 SQL 数据重建镜像，包含内置后台模式恢复记录中的改动。使用旧版本或仍有改动只保存在 Redis 的适配器时，刷新前请确认 `flush(db)` 返回 `True`。
- 两种内置持久化模式都需要独立连接。其他配置若共用 SQLite 连接，请在初始化、刷新或落盘前结束宿主写事务。后台落盘和不带参数的 `flush()` 都无法检查请求会话。
- 创建 workspace 行和初始化 workspace 不再是同一个事务。如果请求在 `ensure()` 之后失败，目录和种子文件会留在数据库里，挂在已提交的 workspace 行下。
- 绑定在单条连接上的会话（把一切包进一个外层事务的测试夹具）不再和库共用这条连接：workspace 行必须真正提交。
- `VFS_SETUP_COMMIT_GRACE_SECONDS`、`VFS_PROCESS_HEARTBEAT_SECONDS`、`VFS_COMMAND_LOG_RETRY_SECONDS` 连同它们配置的等待一起移除。自定义仓储上的 `restore_nodes` / `restore_session` 不再被调用。
- 后台落盘所需的行缺失时，`flush()` 返回 `False`，错误信息会包含 `WorkspaceRowsMissing`。连续失败后，工作区进入死信列表。
- 持久化 workspace 会记录已导入的种子文件路径。移动或删除文件并保存后，重新打开 workspace 或在 Redis 镜像过期后重建，都不会把旧路径下的文件补回来。需要恢复时请显式写入文件。
- 自定义的 `WorkspaceRepository` 必须能在一个新会话上通过 `get_workspace` 返回该行；`ensure()` 用它确认这一行已经提交。
- 自定义仓储的 `update_node_content` 和 `update_session_cwd` 在目标行不存在时应返回 `False`，更新成功时返回 `True`。为兼容旧适配器，返回 `None` 仍按成功处理。
- 可选的 `require_workspace_nodes(db, *, tenant_key, workspace_id, node_ids)` 检查节点及其父目录的 ID 是否仍属于当前 workspace。如果对应行丢失，或 ID 被其他 workspace 复用，SQLAlchemy 适配器会抛出 `iruka_vfs.errors.WorkspaceRowsMissing`。
- 如果仓储要求同一目录下的文件名始终唯一，可以参考 SQLAlchemy 适配器的 `stage_reused_paths`。当一次落盘要复用其他节点腾出的路径时，它会在同一事务里临时改名并保存所有待处理改动，此时事务可能比普通批次大。

## 选择持久化方式与升级 Redis 镜像（未发布）

内置 `persistent` 配置在默认的 `durability="background"` 下也会将恢复记录提交到 SQL。若其他系统需要在写入返回后立即从文件、历史和命名 Agent 表中读到最新数据，可选择 `durability="sync"`。两种模式都能在 Redis 数据丢失后恢复已确认的改动。

```python
from iruka_vfs import build_profile_dependencies, configure_vfs_dependencies

configure_vfs_dependencies(
    build_profile_dependencies(settings=settings, runtime_profile="persistent", durability="sync")
)
```

`VFSDependencies` 和 `build_profile_persistent_dependencies` 也接受同一参数。两种模式都需要内置模型、内置 `pgsql` 或 `sqlalchemy` 仓储和 Redis。数据库必须支持独立连接并启用事务。使用 SQLite 时，请指定 `repository_backend="sqlalchemy"` 并采用文件数据库。请在每条 SQLite 连接上启用 `PRAGMA foreign_keys=ON`，确保删除工作区时同步清理关联记录。临时配置和自定义适配器不享有这些 SQL 持久化保证。

### 升级和降级顺序

1. 暂停写入。使用原来的后台配置，逐个对有待保存改动的工作区调用 `workspace.flush(db)`，包括死信中的工作区，确认均返回 `True`。如有失败，先排除故障。同步模式会拒绝使用仍有待保存改动的后台镜像。
2. 停掉所有旧版进程，包括后台落盘线程。备份同一时点的 SQL 数据和完整的 Redis 快照。若要迁移历史版本和命名 Agent 状态，请保留原镜像和历史键。完成导入之前不要调用 `close(db)`、`refresh(db)` 或清理 Redis。
3. 启动新版之前，即使继续使用默认模式，也要安装六张附加表，包括 `virtual_background_nodes`、`virtual_background_writes`、`virtual_named_agents`、`virtual_file_versions`、`virtual_change_events` 和 `virtual_change_cursors`。已有 PostgreSQL 数据库可在 `vfs_workspaces` 所属的 schema 中，用一笔事务执行[迁移脚本](../sql/virtual_fs_sync_postgresql.sql)。也可用应用的 SQLAlchemy 引擎执行一次下列代码。

   ```python
   from iruka_vfs.sqlalchemy_models import Base

   Base.metadata.create_all(engine)
   ```

   从已有五张附加表的版本升级时，只需新增 `virtual_background_nodes` 和命令日志索引。PostgreSQL 迁移脚本已包含索引。若通过 `create_all` 升级已有表，请另行执行以下 SQL。

   ```sql
   CREATE INDEX IF NOT EXISTS idx_virtual_commands_retention
       ON virtual_shell_commands (tenant_id, session_id, id);
   ```

   **首次执行命令之前**，请统一配置 `VFS_COMMAND_LOG_MAX_ENTRIES`。包括下一步的验证命令在内，首条命令会触发超限清理。需要保留全部旧日志时，请先设为 `0` 或完成归档。

4. 如需迁移仅保存在 Redis 中的历史版本和命名 Agent 状态，先保持其他写入进程停用，以 `sync` 模式启动新版，在后台模式访问前逐个工作区调用 `workspace.ensure(db)`。只有旧镜像没有待落盘改动且回执与 SQL 相符时，首次调用才会尝试导入。用 `workspace.history(db, path, include_content=True)` 核对已知版本，用 `workspace.run(db, "pwd", agent="writer")` 核对当前目录。
5. 恢复写入前，统一配置 `VFS_CHANGE_JOURNAL_MAX_EVENTS`。如果已有工作区的变更日志超过新版默认的 `10000` 条，且需要保留旧事件，请在下次文件变动前先归档，或将上限设为 `0`。
6. 停止迁移进程，统一所有应用和后台线程的版本与模式后启动。此时可以继续使用 `background`。以后如需从后台模式切换到同步模式，请先在原模式下完成所有批次的落盘。

新版同步模式首次执行 `close(db)` 或 `refresh(db)` 时也会检查是否需要迁移。建议先用 `ensure(db)` 完成导入和核对。检测到旧历史键格式损坏时，迁移会抛出 `iruka_vfs.IncompleteWorkspaceSnapshot` 并保留原键。请从同一份完整备份恢复后重试。

旧版 Redis 历史键未绑定 SQL 回执。请使用同一时点的完整可信快照。导入时会核对文件的当前 ID、版本号和正文，但混用不同备份的键仍可能导入错误的历史正文。以前仅存在镜像中的历史和 Agent 状态一旦丢失，无法从 SQL 找回。新版只记录新操作的事件和命令日志，无法补录以前缺失的记录。

**降级前**再次暂停写入，确认后台改动已落盘，用当前版本的 `workspace.close(db)` 释放持久化工作区的干净镜像。全部停掉新版进程后再启动旧版。旧客户端可能无法读取新分片，单独设置 `VFS_REDIS_SHARD_MIN_NODES=0` 不会清理已有分片。关闭临时工作区会丢弃其数据。旧版写入无法同步维护新增的历史、Agent 状态及变更日志表。

### SQL 事务与命令日志

每次宿主写入和每条 Shell 命令链都使用一笔独立事务，在发布 Redis 镜像前提交。回滚宿主请求不会撤销这些提交。两种模式都要在加载工作区时核对 SQL，每条命令都要提交一笔事务，包括 `agent_session` 内的每次 `shell.run(...)`。提交后能承受哪些故障，取决于数据库的持久化设置。

每条返回结果的命令都有正数 `command_id`，指向 `virtual_shell_commands` 中已提交的记录。只读命令也会记录日志。退出码非零时会记录失败，同一条链中先前成功的改动也可能已提交。命令日志、文件变更事件和工作区改动在同一事务中提交。如果提交前插入日志失败，整笔事务都会回滚。即使设置 `VFS_ASYNC_COMMAND_LOGGING=1`，两种模式也都不经过异步日志队列。

每条日志包含命令、解析结果、调用时指定的 Agent 名称、退出码、时间、输出和执行结果摘要。`VFS_COMMAND_LOG_MAX_STDOUT_CHARS`（默认 `8000`）和 `VFS_COMMAND_LOG_MAX_STDERR_CHARS`（默认 `4000`）限制日志中的输出长度，`VFS_COMMAND_LOG_MAX_ARTIFACT_CHARS`（默认 `2000`）控制何时缩短摘要。日志中用 `␀` 表示 NUL 字符。这些处理不会改变命令返回值。内置 SQL 命令日志按租户和工作区跨会话保留最近 `VFS_COMMAND_LOG_MAX_ENTRIES` 条记录（默认 `10000`，`0` 表示不限）。下一条命令会在同一事务内按命令 ID 清理超限记录。过期的 ID 无法再查询。请在升级前归档需要长期保留的日志，或将上限设为零。变更事件单独控制保留条数。

两种模式都会保存文件树、正文和版本号、限额内的历史版本、工作区元数据、默认工作目录、命名 Agent 的当前目录与任务引导。命名 Agent 使用 `cd` 或回读验证时可能只改变自身状态，此时不产生文件事件。当前目录被删除后，Agent 会回到 `/workspace`。Redis 负责加锁和保存运行时镜像。实时通知仍可能遗漏。

| `iruka_vfs.WorkspaceDurabilityError.committed` | 处理方式 |
| --- | --- |
| `False` | 本次操作未提交。排除原因后可按需重试。 |
| `None` | SQL 结果未知。重新读取受影响的路径，核对版本后再决定是否重试。 |
| `True` | SQL 已提交。恢复连接后重新读取，避免重复执行原来的写操作。 |

`flush()` 成功也无法说明上一次操作是否已提交。直接重试 `append` 可能重复追加相同内容。

### 后台落盘中断后的恢复

后台模式在 `virtual_background_writes` 中为每个租户下的每个工作区保存恢复清单、限额内的历史和 Agent 状态。当待写入节点超过 16 个时，前台事务会将它们拆到 `virtual_background_nodes`。之后只替换受影响的节点，直到最后一批落盘清空积压。每次写入都会在同一事务中更新这条记录和 `VFSShellSession.env_json` 中的版本标记 `_iruka_background_v1`，并写入对应的事件和命令日志。直接查询 `virtual_file_nodes`、`virtual_file_versions` 和 `virtual_named_agents` 可能会读到比工作区 API 旧的数据。同步模式会在前台事务中直接更新这些表。

后台线程每批落盘前会在 Redis 中记录 `pending_checkpoint_id`。每批 SQL 事务同时写入文件、更新剩余的待落盘改动，并将回执写入会话的 `_iruka_checkpoint_v1` 字段。最后一批还会更新历史和命名 Agent 表，移除恢复记录和版本标记。宿主更新会话时请保留两个预留字段。后台线程如果在提交后退出，下一个线程可通过回执确认临时节点对应的数据库 ID，避免重复插入。

已存入 `virtual_file_versions` 的历史正文在恢复记录里只保留引用。清单大小仍会随待落盘节点 ID 和未保存的历史正文增加。使用 PostgreSQL 时，库会在提交恢复记录前拒绝超过 255 个字符的文件名，以及包含 NUL 字符的文件名、正文和历史版本。

Redis 被清空或回退到旧快照后，重新连接原数据库，调用 `workspace.ensure(db)` 或读取工作区。库会将 SQL 恢复记录中的改动合并到已落盘的目录树。需要文件、历史和 Agent 表全部更新时，请检查 `workspace.flush(db)` 是否返回 `True`。落盘失败可以排除故障后重试落盘，重复执行原命令可能造成重复写入。

Redis 中部分键缺失或混入旧数据时，可能抛出 `iruka_vfs.IncompleteWorkspaceSnapshot`。如果工作区已经启用 SQL 恢复记录，请暂停写入，调用 `workspace.refresh(db)` 重建镜像，核对文件并确认 `workspace.flush(db)` 成功后再恢复写入。

仅保存落盘回执的旧版和适配器仍需原镜像才能找回尚未进入 SQL 的改动。迁移时如果 `iruka_vfs.IncompleteWorkspaceSnapshot` 提示数据缺失，请暂停写入、保留剩余的键，并从同一时点的完整备份恢复。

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
- `workspace.read_changes(db, *, after=0, limit=100)` 和 `workspace.deliver_changes(db, *, consumer, callback, limit=100)`
- `workspace.recover_change_cursor(db, *, expired, resume_from)` 用于恢复已过期的命名消费者游标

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

内置持久化配置下，两个方法都在返回前提交命令事务。后台模式下，`bash` 会将正式文件表的更新留给后续落盘，`run` 则会在命令结束后调用 `flush`，即使命令抛出异常也会尝试落盘。

如果这次保存抛异常：

- 命令本身也失败：抛出命令的异常，保存失败的信息通过 `add_note` 附加在上面
- 命令成功：抛出保存的异常

后台模式下，`flush()` 返回 `False` 表示本次落盘尚未确认，后台线程会重试。

两种情况都会记录一条 `saving the workspace after <action> failed` 日志，包含 `workspace_id`、`tenant_id`、`action_name` 和异常类型。

### `agent_session`

```python
with workspace.agent_session(db) as shell:
    shell.run("cat /workspace/files/a.md")
    shell.run("edit /workspace/files/a.md --find x --replace y")
```

两种持久化模式下，命令都会逐条提交。后台模式还会在代码块结束时请求一次落盘，出错时的规则与 `run` 相同。`shell.run(cmd, db=other_session)` 可以让某条命令使用另一个 DB 会话。代码块结束后再调用 shell 会抛出 `RuntimeError`。

块内可以调用 `workspace.run`、`workspace.write`、`workspace.edit`，也可以打开别的会话；它们各自排在两条命令之间执行。

如果一个回合跨越多个请求，每条命令调用 `bash(db, cmd)`。后台模式下，结束时调用 `flush()` 并检查结果。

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

### `flush`

新建 handle 后如果只想保存，第一次请调用 `workspace.flush(db)`。未绑定的 handle 调用 `flush()` 会记录警告并返回 `False`，即使本进程中其他 handle 已经用过该数据库。`ensure(db)` 等调用绑定数据库后，可直接用 `flush()`。给已绑定的 handle 传入另一数据库的会话会抛出 `ValueError`。

两种持久化模式下如遇写入异常，都请检查 `WorkspaceDurabilityError.committed` 并重新读取受影响的路径。后台模式的 `flush()` 会请求将已提交到恢复记录中的改动写入正式表。

### `close`

```python
{"operation": "close", "workspace_id": int, "released": bool, "purged": {"nodes": int, "sessions": int, "command_logs": int} | None}
```

`close` 释放进程和状态存储为这个 workspace 持有的内容。`released` 表示是否存在运行时镜像。`purged` 在持久化仓储下是 `None`，在内存仓储下是各类数据被清掉的数量。

- 使用持久化仓储时，`close` 先保存所有批次，再持锁复查。如果 flush 返回 `False` 或发现新的未保存改动，`close` 会抛出 `RuntimeError` 并保留运行时状态。暂停写入并排除保存故障后，可用同一个 handle 重试。
- 内存仓储：不 flush，直接丢弃 workspace 的节点、session 和命令日志。之后用同一个 workspace id 新建 handle 会从 seed 重新开始。
- close 之后，handle 上除 `flush` 和 `close` 以外的方法都会抛 `RuntimeError`。要重新打开持久化的 workspace，新建一个 handle。

`write` 和 `tool_write` 返回的 `bytes_written` 现在是 UTF-8 字节数，之前是字符数。

### 读取

`read_file`、`read_directory`、`file_tree` 可以随时调用。

本地镜像增量维护索引和 UTF-8 总字节数。Redis 目录读取和目录概览各使用一份快照。小型工作区和自定义模型继续使用原格式。内置 `VFSFileNode` 对象在首次访问时创建。

### Redis 分片

节点数达到 `VFS_REDIS_SHARD_MIN_NODES`（默认 `4096`）时，内置模型的节点、路径和目录索引会分片写入带版本号的 Redis 哈希字段。新写入的节点和路径分片会按需压缩。冷读会取回全部分片，访问时再解码。后续读取先核对版本，再获取缺失或已变化的分片。写入时，变动的分片与版本清单一起发布。

- `VFS_REDIS_SHARD_MIN_NODES=0` 停止新写入使用分片格式。已有分片仍可读取。
- `VFS_REDIS_SHARD_CACHE_BYTES` 默认每个进程 `33554432` 字节，按压缩前的 UTF-8 序列化字节数计。请为解码后的对象预留额外内存。设为 `0` 关闭分片缓存。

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

### Redis 键过期

使用 Redis 状态存储时，workspace 的镜像键在 `VFS_REDIS_MIRROR_TTL_SECONDS`（默认 7 天）内没有写入就会过期。没有调用 `close` 的 workspace 不会一直占着 Redis 内存。

- 只有干净镜像会因 TTL 到期而过期。有待保存的改动或待确认的批次时，镜像键不设 TTL。请防止 Redis 淘汰数据，尤其是无法从 SQL 恢复的配置。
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

- `write`、`edit`、`append` 或 Shell 命令改变文件内容时，先前版本会按限额保留。
- `restore` 把旧内容作为一个新版本写回去，所以恢复操作本身也能撤回。恢复当前版本不产生变化；版本不存在时抛 `LookupError`。
- 使用内置 SQL 仓储和 Redis 时，两种模式在 `close(db)`、镜像过期或 `refresh(db)` 后都能找回限额内的历史。同步模式按需读取旧版本。后台模式先将历史写入 SQL 恢复记录，最后一批落盘时再更新 `virtual_file_versions`。删除文件会同时删除它的历史，重新创建同名文件也无法找回。
- 直接向 SQL 导入文件改动时，请将每个文件的 `version_no` 调高到所有已保留版本之上。版本号重叠时，`refresh(db)` 会抛出 `WorkspaceDurabilityError`。请解决冲突后再刷新。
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

`read_changes` 返回按序号升序排列的列表，不含 `after` 本身。`deliver_changes` 返回本次执行的回调数，再次调用可处理下一批。请使用固定的非空消费者名称，最长 128 个字符。同一工作区内，不同名称各自记录进度。

库在 VFS 事务和锁之外逐条调用同步回调。每次回调正常返回都会提交对应事件的进度，返回 `False` 也会确认。处理失败时请抛出异常。投递会停止，异常会传给调用方，下次使用相同名称调用时从未确认的事件继续。

**保留期内按至少一次语义投递。** 如果回调已生效但确认前进程退出，或多个调用共用同一消费者名称，就可能重复处理事件。请按 `event_id` 去重。

**回放范围受保留条数限制。** 每个工作区保留最近 `VFS_CHANGE_JOURNAL_MAX_EVENTS` 条变更事件，默认 `10000`，设为 `0` 可取消上限。写入新事件的事务会同时清理超限记录，进度落后的消费者也无法阻止清理。事件只含元数据，不含文件正文。确认事件和关闭工作区都不会清理日志。这项限制只影响变更事件。

### 消费者游标过期后的恢复

所有写入进程应使用相同上限。调低上限后，下次写入事件时生效。一次操作产生的事件数就可能超过整个保留窗口。以后调高上限也无法补回已删除的事件。库在 `virtual_change_cursors` 中保留空名称的记录，用来保存已清理到的序号。

如果下一条待读事件已过期，`read_changes` 和 `deliver_changes` 会抛出 `iruka_vfs.ChangeHistoryExpired`。清理后首次接入也可能遇到该异常。如果事件在回调期间被清理，回调可能已经生效，确认时仍会收到异常。库不会自动跳过缺失的事件。

- 无状态读取时，传入 `after=exc.earliest_sequence - 1` 可以回放所有保留的事件。使用 `after=exc.latest_sequence` 可以只读取异常记录的末条事件之后的变更。
- 对命名消费者，请将 `deliver_changes` 抛出的异常传给 `recover_change_cursor`。选择 `"earliest"` 表示接受缺失的记录，从最早保留的事件重新消费。若需要完整索引，请先用当前工作区重建索引，再按下例选择 `"latest"`。这只会跳过异常中末条事件及之前的记录，重建期间提交的新事件仍可继续投递。

```python
from iruka_vfs import ChangeHistoryExpired

try:
    workspace.deliver_changes(db, consumer="search", callback=update_index)
except ChangeHistoryExpired as exc:
    # 用当前快照重建索引，完成后再确认跳过缺失的事件。
    index.rebuild(workspace.read_directory(db, "/workspace"))
    workspace.recover_change_cursor(db, expired=exc, resume_from="latest")
    workspace.deliver_changes(db, consumer="search", callback=update_index)
```

示例假设宿主的索引能安全地重复处理快照中已经包含的改动。如果无法保证这一点，请先暂停写入，重新调用 `deliver_changes` 取得反映最新进度的异常，重建索引并恢复游标后再允许写入。游标接口在 Redis 离线时仍可使用，通过工作区 API 重建索引则需要 Redis。

恢复方法返回新的游标序号，下次投递从其下一条开始。如果恢复过程中所选位置或原来的末条事件也已过期，库会再次抛出 `ChangeHistoryExpired`，请按新的缺失范围重新处理。如果其他消费者已推进同一游标，或日志已经被替换，库会抛出 `RuntimeError`，此时可重新调用投递方法获取最新进度。

### 死信的落盘

后台落盘连续失败 `VFS_CHECKPOINT_MAX_FAILURES` 次（默认 5，按默认间隔约 4 秒）的 workspace 会进入死信。待保存或待确认的改动留在运行时镜像里，这期间镜像的 Redis 键不设 TTL。之后后台线程每 `VFS_CHECKPOINT_DEAD_LETTER_RETRY_SECONDS`（默认 60 秒）再试一次，成功后它就离开死信列表，所以会自行结束的故障不需要人工处理。设为 `0` 关闭自动重试。

在 PostgreSQL 上，如果落盘失败只是因为被另一个未结束事务的行锁挡住，这次失败不计数：在 `VFS_CHECKPOINT_BLOCKED_GRACE_SECONDS`（默认 600 秒）内每隔几秒重试一次，超过这段时间后的失败才开始计入上限。设为 `0` 则从第一次起就计数。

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

### 多个数据库

一个进程可以用同一个 Redis 接多个数据库。落盘和命令日志会写入 handle 绑定的数据库。通常按 URL 区分数据库，内存 SQLite 则按 SQLAlchemy engine 实例区分。使用内存仓储时，裸 `sqlite://` 仍是共享占位符，方便多个 worker 共用 Redis 镜像。

### 会改变可观察行为的修复

- 即使同一 Redis 里有租户和 ID 都相同的其他 workspace，`workspace.flush()` 也只使用当前 handle 绑定的数据库。
- 落盘插入了新文件或目录之后，workspace 会一直保持“脏”状态，后台线程会不停地把它重新入队。现在脏标记会被清掉。
- `write` 和 `edit` 全程持有 workspace 锁。后台落盘不会再插到需要创建父目录的 `write` 的两步之间（之前可能报 `invalid virtual parent`）。
- `configure_vfs_dependencies` 现在会让上一套配置的后台线程退出。
- 一个进程接两个数据库时，第二个库的 workspace 的落盘和命令日志之前会写进第一个库。现在写进各自的数据库。
- 仍使用旧异步命令日志机制的配置在丢弃一批日志时会在 `iruka_vfs.service_ops.state` 记录警告。内置持久化配置会绕过该队列。

这些限额会改变已有宿主看到的行为：原来能成功的超过 8 MiB 的写入现在会失败，超过 100000 字符的输出会被截断，目录概览最多 80 行，嵌套重复的搜索模式会被拒绝，超过 10000 个节点或 64 MiB 内容的 workspace 不能再增长。把对应变量设为 `0` 可以恢复原来的行为。

## Shell 新增能力

可选的 `command` 前缀只对本次调用的内置 `ls` 或 `grep` 生效，不启动宿主 shell 或外部程序。重定向仍遵守 workspace 的写入规则。

- `ls docs` 仍然先列目录、在目录名后加 `/`，并显示点文件。`command ls docs` 按名称混排，隐藏点文件，目录名后不加斜杠。加 `-A` 显示隐藏项，`-a` 还会列出 `.` 和 `..`，`-p` 给目录加斜杠。
- `grep needle docs` 仍递归搜索目录，显示绝对路径和行号。`command grep needle docs` 遇到目录返回 2。`command grep -r needle ./docs` 输出形如 `./docs/a:needle`，加 `-n` 才显示行号。没有匹配时返回 1。两个带前缀的命令都保留输出末尾的换行。
- `sed -n 'START,ENDp' <file>` 打印闭区间行范围。不支持其他 `sed` 形式。
- `tail [-n <count>] [file...]` 打印末尾若干行，选项与 `head` 相同。
- 退出码非零的命令会在 `iruka_vfs.integrations.agent.shell` logger 上以 `ERROR` 级别记录，包含命令、退出码、workspace、session、cwd 和 stderr。

## 自定义仓储

自定义 `SessionRepository` 可同时实现以下两个方法来支持后台落盘中断后的恢复。未实现的适配器仍可保存普通批次，但无法处理待确认的落盘。单独实现这两个方法无法提供同步持久化保障。

- `lock_checkpoint_session(db, workspace_id, tenant_key)` 锁定活动会话，使同一会话的落盘串行执行，持锁至事务结束。在锁内返回 `(session, latest_receipt_or_none)`。
- `save_checkpoint_receipt(db, session, receipt)` 在写入节点的同一事务中替换上一批回执。保留其余会话字段，由落盘流程统一提交。

`WorkspaceRepository` 可以提供 `purge_workspace(db, *, workspace_id, tenant_key)`。只有内存仓储实现了它；`close` 把没有这个方法的仓储当作持久化仓储，改为 flush 而不是清除。

`NodeRepository` 新增 `bulk_create_nodes(db, *, tenant_key, workspace_id, payloads)`。内置的 SQLAlchemy、PostgreSQL 和内存仓储都已实现。宿主自带的仓储没有这个方法也能工作：`bootstrap_snapshot` 会退回到逐个调用 `create_node`。

`NodeRepository` 可以提供 `delete_nodes(db, *, tenant_key, workspace_id, node_ids)`：删除这些 id 对应的行，给出的顺序保证目录排在它里面的内容之后；没有对应行的 id 忽略。保存流程用它删除上次保存以来被移除的文件和目录。内置仓储已实现。没有这个方法时，逐个用 `get_node` 取出行再通过会话删除（`db.delete`），这要求是 SQLAlchemy 会话。

`NodeRepository` 的 `restore_nodes` 和 `SessionRepository` 的 `restore_session` 在 0.2.2 到 0.3.0 之间是可选方法，现在不再被调用：workspace 只在它的行提交之后才发布，没有需要重新写入的情况。
