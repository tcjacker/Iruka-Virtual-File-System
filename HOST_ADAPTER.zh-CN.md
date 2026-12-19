# Host Adapter 接入说明

[English Version](./HOST_ADAPTER.md)

`iruka_vfs` 负责 VFS 运行时本身。

宿主服务负责：

- conversations 和 requests
- documents、records 等业务源数据
- project 或 domain 状态
- 单次 agent 执行所选择的 runtime

宿主适配层的职责，是把宿主业务对象翻译成 VFS 能理解的 workspace 输入。

## 当前包结构

这轮重构后，宿主接入可以按下面几层理解：

- 对外包入口：`iruka_vfs/__init__.py`、`iruka_vfs/workspace.py`
- workspace handle 和工厂：`iruka_vfs/sdk/`
- 编排入口：`iruka_vfs/service_ops/`
- 执行细节：`iruka_vfs/runtime/`
- workspace 状态内部实现：`iruka_vfs/mirror/`、`iruka_vfs/cache/`、`iruka_vfs/pathing/`、`iruka_vfs/sqlalchemy_repo/`

像 `iruka_vfs/service.py`、`iruka_vfs/workspace_mirror.py` 这样的旧模块仍然存在，
但主要作用是兼容历史 import 路径，不建议继续作为新实现的归宿。

## 接入职责

宿主适配层应当：

1. 解析 `tenant_id`、`runtime_key`、源记录 id 等宿主上下文
2. 为一个 agent 构建一个 workspace 对象
3. 把宿主内容物化到 `workspace_files`
5. 可选：先调用 `workspace.ensure(db)` 把 workspace 物化出来
6. 对每条虚拟命令调用 `workspace.run(db, "...")`；宿主侧文件访问使用 `workspace.write(...)` / `workspace.edit(...)` / `workspace.read_file(...)` / `workspace.read_directory(...)` / `workspace.file_tree(...)`
7. 在 turn 结束或其他明确的持久化边界调用 `workspace.flush()`

不要把宿主专有业务模型直接暴露给 VFS API。

## 推荐 API

```python
from iruka_vfs import build_workspace_seed, create_workspace

workspace = create_workspace(
    workspace=workspace_model,
    tenant_id=str(workspace_model.tenant_id),
    workspace_seed=build_workspace_seed(
        runtime_key=str(workspace_model.runtime_key),
        tenant_id=str(workspace_model.tenant_id),
        workspace_files={
            f"/workspace/files/document_{document.id}.md": document.body_text,
            "/workspace/docs/brief.md": initial_brief_text,
            "/workspace/docs/outline.md": outline_text,
            "/workspace/docs/style.md": style_text,
        },
    ),
)

workspace.ensure(db)
workspace.write(db, "/workspace/docs/generated.md", "from host adapter")
brief_text = workspace.read_file(db, "/workspace/docs/brief.md")
doc_files = workspace.read_directory(db, "/workspace/docs")
result = workspace.run(db, "edit /workspace/files/document_123.md --find foo --replace bar")
workspace.flush()
```

`workspace.ensure(db)` 也是 host 路径准备后续 `workspace.flush()` 所需 checkpoint 持久化前置条件的时机。
同一个 workspace handle 还会绑定它第一次看到的真实持久层目标。请求级 session 可以变化，但后续不应再把这个 handle 指向另一套数据库。

`RuntimeSeed` 仍然存在于内部实现中，但对宿主侧推荐直接使用 workspace facade。

## Agent 调用链

宿主侧正常的执行路径是：

```text
create_workspace(...)
  -> sdk.workspace_factory.create_workspace(...)
  -> VirtualWorkspace

workspace.ensure(db)
  -> service.ensure_virtual_workspace(...)
  -> service_ops.bootstrap.ensure_virtual_workspace(...)

workspace.run(db, "...")
  -> service.set_workspace_access_mode(mode="agent")
  -> service.run_virtual_bash(...)
  -> integrations.agent.shell.run_virtual_bash(...)
  -> mirror.mutation.execute_workspace_mirror_transaction(...)
  -> runtime.executor.run_command_chain(...)
  -> service.set_workspace_access_mode(mode="host")

workspace.flush()
  -> service.flush_workspace(...)
  -> service_ops.file_api.flush_workspace(...)
  -> mirror.serialization.peek_workspace(...)        # 没有未保存的修改：到此返回
  -> mirror.checkpoint.run_checkpoint_cycle(...)
  -> mirror.checkpoint.flush_workspace_mirror(...)
```

宿主适配层应尽量只依赖 workspace 对外方法，除非你确实需要介入更底层的实现细节。

## 生命周期约束

建议把一个 workspace 视为一个 agent 的单线程执行上下文。workspace 可以跨多个 turn 存续，但同一个 workspace 上的命令执行应保持串行。

必须遵守的约束：

- 不要在同一个 workspace 上并发执行命令
- 不要跨请求或跨线程共享一个活跃的 SQLAlchemy `Session`
- 可复用对象里只保留 workspace 标识和文件绑定，不保留请求级运行时资源
- 调用 `workspace.ensure(db)`、`workspace.run(db, "...")` 和文件方法时，总是传入当前请求的 DB session
- 访问模式交给高层方法切换；它们结束后 workspace 处于 `host` 模式。模式是 workspace 级状态，不为并发调用方提供隔离
- 把 `workspace.flush()` 作为显式的持久化动作
- 在 Redis profile 下，把 Redis 视为运行态唯一事实来源，把进程内 mirror 对象视为事务内的临时工作对象
- `workspace.write(...)` 默认覆盖已有文件；不允许覆盖时传 `overwrite=False`（已存在会抛 `FileExistsError`）。shell redirect 要用 `>|` 才会覆盖
- 一个 agent 回合有多条命令时，用 `with workspace.agent_session(db) as shell:`，模式切换和 flush 只发生一次；只有回合跨多个请求时才使用 `enter_agent_mode` / `bash` / `enter_host_mode`
- agent 会话打开期间要持续写入某个文件（实时转录、事件日志）时，用 `workspace.append(db, path, content)`；它在两种访问模式下都可用，并且相对正在执行的命令是原子的
- workspace 生命周期结束时调用 `workspace.close(db)`；不调用的话运行时镜像会一直留在内存里，使用内存仓储时整个 workspace 的数据都会留着
- 如果要依赖 host 路径的 `workspace.flush()` 落库，先确保已经执行过一次 `workspace.ensure(db)`，因为它会准备 checkpoint 持久化路径
- 同一个 workspace handle 的持久层目标要保持稳定，不要跨不同数据库复用同一个 handle

这样可以在复用 Redis workspace 状态的同时，避免 stale session 和跨请求运行时对象带来的问题。

## 最小映射模型

典型文档场景下的映射关系：

- host conversation/request -> 选择 runtime / workspace
- host document/resource -> 一个 VFS 文件，例如 `/workspace/files/document_123.md`
- host project state -> `/workspace/docs/...` 下的辅助文件

## 最小输入要求

适配层至少需要提供：

- `workspace`
- `runtime_key`
- `tenant_id`
- `workspace_seed`

## 实践建议

建议在宿主项目里单独维护一个 `vfs_adapter.py` 或类似模块，把以下逻辑集中到一起：

- workspace 查找
- `create_workspace(...)` 构造
- `workspace_files` 构造
- turn 结束时的 `flush()`

业务层只调用 adapter，不直接拼底层参数。
