# 变更日志

## 未发布

### 新增

- **默认的 `background` 模式会先将待落盘改动提交到 SQL。** 使用内置模型、Redis 和 PostgreSQL 或文件型 SQLite 时，每个工作区在 `virtual_background_writes` 中保留恢复清单，积压较多时将节点拆到 `virtual_background_nodes`，后台落盘时更新正式表。需要立即更新正式表时可用 `durability="sync"`。两种模式都使用独立连接，在加载工作区时核对 SQL，Redis 丢失后仍可恢复限额内的历史版本和命名 Agent 状态。
- **命令和日志在同一事务中提交。** 每条返回结果的命令都有正数 `command_id`，包括只读命令和退出码非零的命令。两种模式都要为每条命令提交一笔 SQL 事务，绕过异步日志队列。内置 SQL 命令日志按租户和工作区跨会话保留最近 `VFS_COMMAND_LOG_MAX_ENTRIES` 条记录（默认 `10000`，`0` 表示不限）。重试前请先检查 `WorkspaceDurabilityError.committed`。
- **两种模式都支持回放最近的变更。** 后台落盘前即可用 `workspace.read_changes` 和 `workspace.deliver_changes` 读取已提交的事件。请用 `event_id` 去重。实时监听和 Redis Pub/Sub 仍可能漏掉通知。每个工作区保留最近 `VFS_CHANGE_JOURNAL_MAX_EVENTS` 条事件，默认 `10000`，`0` 表示不限。待读事件已被清理时，消费者会收到 `ChangeHistoryExpired`。使用 `workspace.recover_change_cursor` 可显式恢复命名消费者的进度。
- **Redis 镜像分片。** 使用内置节点模型的工作区达到 `4096` 个节点后，会通过带版本号的分片减少传输量。新写入的节点和路径分片可按需压缩。冷读仍取回全部分片，访问时再解码。`VFS_REDIS_SHARD_MIN_NODES` 和 `VFS_REDIS_SHARD_CACHE_BYTES` 分别控制分片写入和本地缓存。
- **后台落盘中断后可以继续。** 下次落盘会根据 SQL 回执复用已提交的节点 ID，最后一批落盘会移除恢复记录。重试落盘不会重复写入命令日志和事件。
- **统一升级所有进程。** 先暂停写入，用旧配置确认所有改动已落盘，再停止旧版进程。启动任一模式前都要安装六张附加表。若要导入符合条件的历史和 Agent 状态，请保留完整的 Redis 快照，并在同步模式下首次执行 `workspace.ensure(db)`。旧事件不补录。升级与降级步骤见[升级指南](docs/api-upgrade-guide.zh-CN.md)。
- **`command ls` 和 `command grep`** 可在单次调用中关闭 agent 默认行为。`command ls` 隐藏点文件、按名称排序，`command grep -rn needle docs` 显式指定递归和行号。两者均为虚拟命令，原有 `ls` 和 `grep` 的默认行为不变。
- **`awk` 可以运行完整的程序：** 多条规则、`BEGIN`/`END`、变量、数组、算术、`if`、循环、`printf`、`-v name=value`，以及字符串和数学函数。以前只能 print，外加三种固定写法。程序内读写文件、执行命令、`getline`、自定义函数和 `RS` 会被拒绝，并说明原因。运行超过搜索时间上限（`VFS_SEARCH_TIME_BUDGET_SECONDS`），或者文本、输出超过 `VFS_MAX_FILE_BYTES` 时会停止。算出来的非整数按六位有效数字显示，和真实的 `awk` 一样。
- **`grep -b` / `rg -b`** 显示该行的字节偏移；加 `-o` 时是匹配处的偏移。
- **模型评测加入 MCPMark：** `python -m benchmarks.agent_tasks --suite mcpmark` 在虚拟 shell 里运行 MCPMark 的 40 道文件系统题，用它自己的验证脚本判分。数据用 `python -m benchmarks.agent_tasks.mcpmark` 下载一次即可。见 `docs/model-benchmark.zh-CN.md`。
- **多个 Agent 共用一个工作区。** `run`、`bash`、`agent_session` 和 `run_virtual_bash` 接受 `agent="名字"`。每个名字有独立的当前目录和任务引导。不传名字的调用共用一个当前目录。工作区锁保证命令和宿主写入逐条执行。当前目录被删除时，Agent 回到 `/workspace`。
- **`cmd || other`**：只在 `cmd` 失败时执行 `other`，可以和 `&&`、`;` 像在 shell 里一样连用。以前除了 `|| true`、`|| :`、`|| help`、`|| echo text` 之外都是解析错误；这四种写法的行为和 artifacts 不变。
- **分组：** `( a; b )` 和 `{ a; b; }` 把里面的命令当作一步执行，后面可以接 `| cmd`、`> file` 或 `>> file`。`( ... )` 里的 `cd` 不会带到分组外面。分组里的控制流仍然会在执行任何命令之前被拒绝。
- **`awk`** 在 `print` 之外只多支持这几种固定写法：`{gsub(/re/, "text"); print}`（以及 `sub`，`&` 表示匹配到的内容）、`{n[$3]++} END {for (k in n) print k, n[k]}`（或 `n[$1] += $2`）、`{s += $2} END {print s}`。键按第一次出现的顺序输出。
- **`find -printf`** 支持 `%p`、`%P`、`%f`、`%h`；**`find -type l`** 不匹配任何东西（工作区里没有链接），所以 `-type f -o -type l` 就是文件。
- **`test` 和 `[ ... ]`**：支持 `-e`、`-f`、`-d`、`-s`、`-n`、`-z`、`=`、`!=` 和前置的 `!`，只返回退出码 0 或 1、不输出内容，用于 `test -f log && cat log || echo missing` 这类写法。
- **`mv -t DIR SOURCE...`** 和 `cp -t DIR SOURCE...`。
- **性能评测：** `python -m benchmarks.performance` 测 18 条命令在虚拟 shell 和 bash 里的耗时，测更大的 workspace 和多线程，并对比 77 条命令在两边的行为。见 `docs/performance-benchmark.zh-CN.md`。

### 变更

- 创建或重建镜像之前，请先提交或回滚对 workspace 行 `metadata_json` 的修改。如果 SQLAlchemy 仍记录着待保存的元数据改动，`ensure(db)`、`bootstrap_snapshot(db)` 和 `refresh(db)` 会抛出 `WorkspaceNotCommittedError`，保留这些改动。
- `refresh(db)` 在工作区锁内从已提交的数据重建镜像。读取或重建失败时，原镜像仍可读取。
- **破坏性变更：调用 `ensure()` / `bootstrap_snapshot()` 之前先提交 workspace 行。** 初始化不再通过你传入的会话写入。目录、种子文件和 shell 会话在库自己的连接上插入并提交，提交之后才发布 workspace。那条连接看不到 workspace 行时抛 `iruka_vfs.WorkspaceNotCommittedError`。因此初始化不再随请求回滚，`ensure()` 之后 `flush()` 立即可用。见升级指南的"初始化在自己的连接上提交"。
- 这样一来，运行中的 workspace 背后一定有已提交的行，为相反情况准备的机制随之移除：等待请求提交（`VFS_SETUP_COMMIT_GRACE_SECONDS`）、状态存储里的进程心跳（`VFS_PROCESS_HEARTBEAT_SECONDS`）、按运行中的 workspace 重新写入丢失的行（不再调用 `restore_nodes` / `restore_session`）、命令日志等待 shell 会话（`VFS_COMMAND_LOG_RETRY_SECONDS`）。
- **后台落盘会报告缺失的行。** `flush()` 返回 `False` 并记录 `WorkspaceRowsMissing`。连续失败后，工作区进入死信列表。
- 在 PostgreSQL 上，落盘遇到外键错误（23503）现在计为失败；只有行锁超时（55P03）仍然不计数地重试。
- **访问模式已移除。** workspace 不再有 `host` / `agent` 模式，也不会再因为模式不对抛 `PermissionError`：`bash` 之前不需要 `enter_agent_mode`，`write`、`edit`、`restore` 在 agent 工作期间也能执行，排在两条命令之间。`enter_agent_mode`、`enter_host_mode`、`set_workspace_access_mode`、`get_workspace_access_mode` 作为已弃用的调用保留，会发出警告；前三个会保存（除非 `flush=False`），最后一个恒返回 `"host"`。`virtual_access_mode` 不再写入 workspace 元数据，旧值在下一次 `ensure` 时移除。
- 后台模式下，**`run` 和 `agent_session` 在结束时请求一次落盘**。旧版切换到 Agent 模式时还会在第一条命令前触发落盘。现在宿主的 `write`、`edit`、`restore` 由后台线程或 `flush()` 完成落盘。使用内置持久化配置时，每次改动仍在返回前提交到 SQL。若结束时落盘抛出异常，且代码块本身也抛出异常，库会抛出代码块的异常并将落盘异常附为备注。代码块成功时则抛出落盘异常。日志内容是 `saving the workspace after <action> failed`，取代原来的 `workspace mode recovery failed`。
- `workspace.run` 不再付两次模式切换的开销。使用内存仓储时，一条没有内容要保存的命令在本地内存上约 0.12 毫秒（原 0.44），在 Redis 上约 4.5 毫秒（原 27）。
- **`find` 按起点的写法输出路径**，和真实的 find 一致：`find src` 输出 `src/app.py`，`find .`（或不写路径）输出 `./src/app.py`，只有起点是绝对路径时才输出绝对路径。以前一律输出绝对路径，所以 `find chapters -name '*.md' | sed 's#^chapters/##'` 什么都没改。`-path` 按输出的形式匹配。`find -delete` 仍然报告它删掉的绝对路径。宿主如果从相对起点的 `find` 输出里读路径，现在拿到的是相对路径。
- `python`、`perl`、`sh`、`bash`、`node` 等被拒绝时会给出该用哪些命令，不再只是 "Try: help"。
- 进程替换 `<( ... )` 有了自己的解析错误（`unsupported_process_substitution`）；以前会被当成名为 `(sort` 的文件。
- 宿主如果按 `unsupported_or_fallback` 这个解析错误做判断，普通的 `|| command` 不会再触发它。
- 随着命令行改为只扫描一次：接受 `cmd > out 2>&1`；`cat a || cat <<EOF` 和 `cat <<EOF > a && echo ok`（heredoc 首行后面还有命令）按命令链执行；分组可以跨行；here-string 后面可以接管道（`grep x <<< 'text' | sort`）；`ls & pwd` 会以 `unsupported_background` 被拒绝，不再把 `&` 和 `pwd` 当成 `ls` 的参数；命令中间出现的 `( ... )` 会以 `unsupported_group_position` 被拒绝。
- 双引号里的 `\$` 和 `` \` `` 现在得到 `$` 和反引号，和 shell 一致；以前反斜杠会留在文本里。
- **`mv` 会替换已存在的文件**，和 shell 一致，所以 `sed ... f > f.tmp && mv f.tmp f` 可以直接用。被替换的内容保留在文件历史里（`workspace.history` / `restore`）。`mv -n` 保留已有文件。把目录移到文件上、或移到同名的已有目录上，仍然会被拒绝。`cp` 和 `>` 仍然不会替换文件。
- 包内代码不再经由 `iruka_vfs.service` 调用：每个函数直接从定义所在的模块导入它要用的东西。这个模块和它的下划线别名仍然保留，供读取它们的宿主使用；但替换其中某一个（`service._write_file = ...`、`patch.object(service, "run_virtual_bash")`）不再改变包自身的调用。请改为替换定义所在的模块，例如 `iruka_vfs.integrations.agent.shell.run_virtual_bash`。

### 修复

- **持久化 workspace 关闭前会保存所有批次。** 如果保存失败或释放前又有写入尚未落盘，`close(db)` 会抛出异常并保留运行时状态。落盘时发现要更新的文件行丢失，也会报告失败。
- **保存后重新打开时，已移动或删除的种子文件不再出现在原路径。** SQL 仓储可以在一次落盘中保存文件名互换、删除后同名重建等操作。Redis 增量写入也不会再使已删除的文件重现。
- **同一租户、同一 ID 在不同数据库中的 workspace 相互隔离。** 新 handle 若只用来保存，首次要传 `workspace.flush(db)`。绑定后，`flush()` 和 `on_change` 只针对该数据库。
- **单文件大小、节点数和总字节数限制也适用于初始文件和后续补充的种子文件。** 写入时按 UTF-8 字节数判断增长，字符数相同也可能超限。
- **`cp a d && rm a` 遇到已存在的 `d/a` 时会停在复制这一步。** `cp -t` 和 `mv -t` 要求目标是已有目录。`rm`、`rmdir` 和 `mv` 的源路径末段不能是 `.` 或 `..`。
- **`find` 按非、与、或的优先级短路求值，只允许一个末尾动作。** `find . -name a -o -name b -delete` 只删除匹配 `b` 的项。要同时选中两者，用 `find . \( -name a -o -name b \) -delete`。不支持的表达式会在执行动作前报错。
- `find -print0 | xargs -0` 使用 NUL 分隔路径，保留文件名中的换行符。`grep -F` 按字面量匹配形似正则表达式的文本。
- 本地镜像增量维护目录索引和字节数。Redis 目录读取和目录概览各使用一份一致的快照，内置节点对象按需创建。
- 仍使用异步命令日志的配置在 SQLite 文件忙时，日志线程会尝试三次才丢弃整批日志。遇到其他写入错误时仍会立即丢弃。
- **命名字符类**（`[[:space:]]`、`[[:digit:]]`、`[[:alpha:]]` 等）在 `grep`、`rg`、`sed`、`awk` 里可以用了。以前它们被当成一组普通字母，结果什么都匹配不到，也不报错。字母只算 ASCII，和 `tr` 一样。写了不存在的类，或者只写一对方括号的 `[:space:]`，会报错。
- **`ls -l` 的大小按字节算，** 和 `wc -c` 一致。以前显示的是字符数，非 ASCII 文本会偏小。
- **多线程下的内存仓储：** 另一个线程往别的 workspace 里加文件时，命令可能抛出 `dictionary changed size during iteration`。现在新增行在锁内进行，查找时遍历的是一份副本。
- **`head`、`tail` 带多个文件时**，从每个文件各取相应的行，并加上 `==> 名字 <==` 标题；`-q` 不输出标题。以前把几个文件当成一段文本，所以 `head -n 1 a b` 会悄悄漏掉 `b`。
- **`find` 没找到东西时退出码为 0**，和真实的 find 一致，所以 `find ... && next` 会继续执行。以前是 1。
- **`grep` / `rg` 只搜一个文件时**，只输出匹配的行，不带路径，加了 `-n` 才有行号，所以 `grep x f | cut -d, -f3` 能取到正确的列。`-H` 可以带上路径。搜目录或多个文件时仍然是 `路径:行号:内容`。
- **`grep -c`** 会列出没有匹配的文件，计数为 `0`；`rg -c` 不列，和真实的 rg 一致。
- **使用数据库仓储时，`rm` 抛 `InvalidRequestError`，而且数据库里的行从未被删除。** `rmdir`、`find -delete`、覆盖已有文件的 `mv` 同样如此。命令相关的测试都跑在内存仓储上，走的是另一条路径。现在删除先记在运行中的 workspace 里，由保存流程在库自己的连接上删除对应的行，和其他变更一样；自定义 `NodeRepository` 可以提供 `delete_nodes`（没有时，逐行加载后通过保存用的会话删除）。
- `mv` 不再同时通过请求会话写被移动的那一行。那次写入会在请求事务里留下一个行锁，保存流程可能因此等待。
- **改动超过 64 个文件时，`flush()` 返回 `True` 但仍有修改未保存**：它只写一批，其余留给后台线程。现在会继续保存，达到重试上限时仍有改动则返回 `False`。
- 未命名的调用者进入了上次保存之后新建的目录，或者它已保存的当前目录被另一个 agent 删除时，保存会因外键失败。现在会话行会写入新目录的 id，或者 `/workspace`。
- **`patch --unified` 和 `edit --find` / `--replace` 接受以 `--` 开头的值。** 以前这些选项后面的词会被当成另一个选项，所以直接写在参数里的 unified diff（第一行是 `--- a/file`）会被拒绝并提示 "require either --unified …"，`edit f --find '--quiet' --replace '--verbose'` 则提示 "require --find and --replace"。
- **`mv a a`** 的提示是 "redirect: file already exists … rerun the same command with >|"，这个建议对 `mv` 不适用。现在会说明两者是同一个文件。
- 基准把以“搜索无匹配”结尾的命令链（`cat f; rg word f`，退出码 1、stderr 为空）算成了失败命令。
- **管道会在第一个退出码非 0 的命令处中断**，即使那只是一个状态：`diff a b | grep '^>'` 返回的是未过滤的整段 diff，`grep word f | wc -l` 返回空且退出码为 1，而 shell 会输出 `0`。现在只要该命令没有报错信息，管道后面的命令就继续执行，退出码由最后一个命令决定。带报错信息失败的命令（`cat missing | wc -l`）仍然会中断管道，并返回它的报错和退出码。
- **带引号的运算符会被当成运算符**（当它是一个完整的参数时）：`grep '|' file` 被当成管道执行，`echo '>' x` 会创建文件 `x`，`echo '2>&1'` 会丢掉参数。引号里的文字还会被当成语法检查或改写：`grep 'a || b' f` 和 `grep '&>' f` 被拒绝，`echo 'a << b'` 报缺少 heredoc 结束符，`echo 'a 2>/dev/null b'` 丢了其中的文字，`echo 'x;y' && cat <<EOF` 在引号里的 `;` 处被切断。现在命令行只扫描一次、切成 token（`iruka_vfs/shell_lexer.py`），后面每一步都只处理 token。
- **`mv file dir/` 而 `dir/file` 已存在**时，会报告成功，但已有文件的内容没有变。现在和其他移到文件上的 `mv` 一样，会替换它。

## 0.3.0

### 从 0.2.x 升级

- **按 0.2.1 的预告移除：** `workspace.access_mode()`、`workspace.write_file()`、`workspace.tree()`、`create_workspace_handle()` 和 `VirtualWorkspaceHandle`。调用会抛 `AttributeError`，导入会抛 `ImportError`。请改用 `workspace.write(db, path, content, overwrite=False)`（原来 `write_file` 返回冲突 payload 的地方，现在抛 `FileExistsError`）、`workspace.file_tree(db)` 或 `workspace.ensure(db, include_tree=True)["tree"]`、`create_workspace()` 和 `VirtualWorkspace`；`access_mode()` 没有替代。完整对照表见 `docs/api-upgrade-guide.zh-CN.md`。升级前可以先在 0.2.3 上用 `-W error::DeprecationWarning` 跑一遍自己的测试，找出还在用的地方。
- **`cat`、`head`、`tail`、`sed`、`tr`、`tee` 的 `stdout` 保留文本结尾的换行。** 拿它和固定字符串做精确比较、或者按 `"\n"` 切分的代码会多看到一个 `\n`；`splitlines()` 不受影响。
- **以前能执行的 agent 命令现在会被拒绝：** 单引号之外带 `$NAME` 的命令行，以及包含 `for`、`while`、`if` 等控制流关键字的命令。详见下面的“变更”。
- 不带选项的 `wc FILE` 输出三个数字和路径，不再只输出行数。

### 新增

- **模型评测**（`benchmarks/agent_tasks`，不属于安装包）：26 道由模型通过虚拟 shell 完成的文件任务，按通过率、干净通过率和失败命令的类别打分。支持 Anthropic（官方 SDK）、OpenAI、OpenRouter、DeepSeek 以及任何 OpenAI 兼容的接口；参考运行不需要模型。每道题的参考解法都由测试套件运行，题目不会落后于命令集。见 `docs/model-benchmark.zh-CN.md`。

- **模型最先想到的几种 shell 写法**（跑模型评测时发现的）：`printf <格式> [参数...]`（`%s %b %d %i %f %%`、`\n` 和 `\t`；和真实的 printf 一样，格式里没有换行就不输出换行）、`find -maxdepth <n>`、`grep` 和 `rg` 的 `-i`，以及 `grep` 的 `-r` / `-R`（它本来就递归搜索目录）。

- **目录和成批文件。** `rm` 可以带多个路径，`-r` 删除目录及其内容，`-f` 忽略不存在的路径；`rmdir` 删除空目录。`mv` 可以移动、重命名目录，也可以把多个源移进一个已有目录。`cp -r` 复制整棵目录树，`cp a b dir/` 复制多个文件。参数里未加引号的 `*`、`?` 会展开成匹配的路径（`**` 跨目录），所以 `rm /workspace/tmp/*.log`、`wc -l src/*.py` 可以直接用；加了引号的按原文传递。`ls` 支持 `-R`、`-a`、`-1`、`-d` 和多个目标。有意拒绝的情况：删除 `/workspace` 本身、删除 shell 当前所在的目录、把目录移动或复制到它自己里面、`cp` 覆盖已有文件。
- **文本处理。** 新命令 `uniq`、`cut`、`tr`、`diff`（只输出有差异的行，`-u` 为 unified 格式；退出码 1 表示"有差异"）、`tee`、`nl`、`rmdir`、`true`、`false`。`sort` 支持 `-r -n -u -f -k -t`；`wc` 支持 `-l -w -c -m`，不带选项时和真实的 wc 一样输出行数、词数、字节数；`cat` 支持 `-n` 和 `-A`（可以看出文件末尾有没有换行）。`sed` 支持任意分隔符的 `s/old/new/[g]`、`d`、`p`、`a`、`i`、`c`、`q`，行号和 `/正则/` 地址，`-n`、`-E`、`-e` 和原地修改的 `-i`。`awk` 支持按字段打印的写法（`awk -F, 'NR > 1 && $3 >= 30 {print $1, $2}'`），其余写法会明确说明不支持。`grep` 和 `rg` 新增 `-w -o -x -E -F -h -q -L -e -m -A -B -C`、`--include` / `--exclude`，`rg` 另有 `-g`、`-t` 和 `--files`。`find` 新增 `-iname`、`-path`、`-mindepth`、`-not`、`-empty`、`-delete` 和 `-exec … {} +`。另有 `xargs -I {}` 和 `-n 1`、`tail -n +N`、`head -n -N`、`echo -e`、`basename PATH SUFFIX`。
- **shell 语法。** 一条命令可以写成多行，每行一条。heredoc 结束行之后可以继续跟命令，也可以再跟 heredoc。`command < file` 把文件作为输入。`2>&1` 在任何位置都接受，写在管道之前时会把报错文本交给下一条命令。`|| echo <文本>` 加入了可用的回退写法。

### 变更

- 单引号之外的 shell 变量（`$NAME`、`${NAME}`）现在是解析错误。以前会按字面文本传下去，于是 `rm -rf $DIR/tmp` 会去找名叫 `$DIR` 的路径。
- `for`、`while`、`if` 等控制流关键字会让整条命令被拒绝（`unsupported_control_flow`），一条都不执行；报错会提示改用通配符或 `find -exec`。
- 单引号里的 `$(...)` 和反引号按文本处理（和真实 shell 一致），不再被拒绝。
- `wc FILE` 输出行数、词数和字节数；以前只输出行数。`wc -l` 不变。
- 对管道输入使用 `grep -n` 时，行号是输入里的真实行号；以前是按匹配顺序编的 1、2、3。
- **`cat`、`head`、`tail`、`sed`、`tr`、`tee` 返回的文本保留原样的结尾。** 文件以换行结尾时 `cat f` 返回 `"a\nb\n"`，不以换行结尾时返回 `"a\nb"`；以前两种情况都是 `"a\nb"`。模型看不到结尾换行，就以为最后一行没有结束，用 `printf '\nline' >> f` 追加，结果多出一个空行。宿主如果拿这些命令的 `stdout` 和固定字符串做精确比较，现在会多看到一个结尾换行；按行输出的命令（`ls`、`grep`、`find`、`wc`、`echo` 等）不变，一条命令链里只保留最后一条命令的结尾。

### 修复

- **经过管道的计数会少 1。** 命令的输出保存时不带结尾换行，管道里的下一条命令拿到的也是这样，于是 `grep -n TODO file | wc -l` 在有两行匹配时回答 1，退出码还是 0。现在管道里的命令收到的是完整的行（`echo -n` 仍然不带换行）。
- **`find -exec` 里的错误被当成"没有匹配"。** `find … -exec grep -P TODO {} \;` 用了这里的 `grep` 不支持的选项；错误被丢掉，命令返回空结果、退出码 0。现在只有退出码为 1 且没有报错信息的 `grep`/`rg` 才算没有匹配，其他情况会中止 `find` 并报告出来。
- **heredoc 无法写入含反引号、`$(` 或 `||` 的文本。** 正文和命令行一样被当作 shell 语法检查，于是带代码片段的 Markdown 或 Python 文档字符串被当成"命令替换"拒绝。正文是内容：定界符带引号（`<<'EOF'`）时按原样写入。定界符不带引号时，正文里有 `$(` 或反引号仍会被拒绝（因为这里不会做展开），报错会提示给定界符加引号。
- **`cat a b` 会在两个文件之间多出一个空行。** 内容之间用换行拼接，而每个文件本身已经以换行结尾，于是 `cat a b > c` 写出的文件里多一个空行，`cat a b | wc -l` 多数一行。现在按原样首尾相接。
- **多行命令被当成一条执行。** 分两行写的 `pwd` 和 `ls` 实际执行的是 `pwd ls`；heredoc 结束行之后的命令会被拒绝。现在每行是一条命令。
- `ls a b` 只列出第一个目标。`echo -e 'a\nb'` 写出的是 `-e a\nb`。`2>&1` 被拒绝，尽管报错信息里推荐用它。
- **初始化提交之前执行的命令，其日志会被丢弃。** 日志行指向 shell 会话，而在调用 `ensure()` 的请求提交之前，其他连接看不到这个会话；日志写入线程的插入因外键失败，整批日志被丢掉，同一批里其他 workspace 的日志也一起丢。现在这类日志会留在内存里，每秒重试一次，最长 `VFS_COMMAND_LOG_RETRY_SECONDS`（默认 120 秒，最多 2000 条）；因此失败的一批会按会话逐个写入，只有会话缺失的那部分等待。仅涉及 PostgreSQL：SQLite 默认不检查外键。

### 测试

- 进程退出时让正在进行的落盘做完的钩子，以及落盘线程在退出时把手上的条目放回队列，现在都有测试覆盖。
- 测试套件和 `examples/standalone_sqlite_demo.py` 里的 SQLite 引擎现在检查外键。
- 除了检查弃用警告的那一个，测试不再调用已弃用的 `write_file()`。

## 0.2.3

### 修复

- **数据库里什么都没有时也可能报告保存成功。** 只要初始化 workspace 的事务还没提交，或者事务已回滚而进程仍在运行，对已有文件的修改在落盘时更新的是不存在的行。这种更新什么都不改、也不报错，于是 `flush()` 返回 `True`，镜像被标记为干净。这次修改此后不会再进数据库，提交之后也一样，直到同一个文件被再次写入。现在落盘会先确认这些行存在：行缺失期间 `flush()` 返回 `False`，修改保持未保存状态，落盘会重试且不计入失败次数（只记一次 WARNING）。按正常顺序 `ensure` → 写入 → 提交时，如果后台落盘赶在提交之前运行，也会出现这个问题。
- **进程仍在运行、但初始化被回滚的 workspace 会被重新写入。** 此前只处理创建者已不再报到的情况。现在，从某次落盘第一次发现行缺失算起，超过 `VFS_SETUP_COMMIT_GRACE_SECONDS`（默认 60 秒）仍然缺失的行，会按镜像内容、沿用原有 id 重新写入。如果那个事务其实还开着，它占着相同的主键，插入会失败，不会写出两套目录树。

### 升级说明

- 在 `ensure()` / `bootstrap_snapshot()` 之后、提交之前调用 `flush()`，现在一律返回 `False`，不再只是新建了文件时才如此。请先提交，再落盘。
- 没有 `restore_nodes` / `restore_session` 的仓储无法恢复被回滚的初始化；这时 `flush()` 会一直返回 `False` 并在日志里说明原因，而不是返回 `True`。

## 0.2.2

### 修复

- **多个进程同时初始化同一个新 workspace 时会各建一套。** 每个进程都看到镜像不存在，各自在数据库里建目录树和 shell 会话，最后写入的镜像覆盖其余几份以及已写进去的内容。4 个进程会在数据库里留下 4 套目录树、4 个会话，并丢失若干行。`ensure` 和 `bootstrap_snapshot` 现在在构建镜像期间持有 workspace 锁；其余进程等待（最长 `VFS_BOOTSTRAP_LOCK_WAIT_SECONDS`，默认 120 秒，超时抛 `TimeoutError`），然后直接使用已建好的镜像。
- **创建者在提交前退出的 workspace 永远无法保存。** 它的镜像仍在 Redis 里，接管的进程读写都正常，但镜像指向的行已被回滚，每次落盘都失败。镜像现在会记下构建它的进程，直到某次落盘在数据库里看到了这些行。如果行不存在、该进程也不再报到（`VFS_PROCESS_HEARTBEAT_SECONDS`，默认 10 秒，连续三次未报到视为已退出），落盘会按镜像内容、沿用原有 id 把这些行重新写入。需要仓储提供 `restore_nodes` / `restore_session`（SQLAlchemy 和 PostgreSQL 仓储已提供）。
- **新目录里的新文件超过一批落盘的数量（64）时永远无法保存。** 每批先取最新的节点，新目录始终排不进和它的文件同一批，每次落盘都以 "flush could not remap temporary parent ids" 失败。现在每批先写新目录，再写目录里的内容。

### 变更

- `workspace.flush(db)` 可以传入请求的会话。还没有做过其他 workspace 调用的进程（只负责保存的 worker）现在也能落盘；此前 `flush()` 在这种进程里不声不响地返回 `False`。
- `flush()` 返回 `False` 时，会在 `iruka_vfs.service_ops.file_api` 上记录一条说明原因的 WARNING。

## 0.2.1

### 从 0.2.0 升级

- **重定向现在会以换行结束输出**，与 shell 一致。连续两次 `echo a >> f` 得到 `a\na\n`，此前得到 `aa`。由 `echo … > f`、`grep … > f` 等写出的文件末尾会多一个换行。`cat` 和 heredoc 原样复制内容，`echo -n` 不写换行。逐字节比较这类文件的代码需要把换行算进去。
- **死信现在会真的出现，也会自己消失。** 失败的落盘此前会无限重试（见"修复"）；现在连续失败 `VFS_CHECKPOINT_MAX_FAILURES` 次（约 4 秒）后进入死信，之后每 `VFS_CHECKPOINT_DEAD_LETTER_RETRY_SECONDS`（默认 60 秒）重试一次，直到保存成功。基于 `list_dead_letter_workspaces()` 的告警在数据库短暂不可用时可能触发。
- 多个进程共用一个 Redis 时，请全部升级：旧版本的进程在第一次调用时仍会覆盖正在用的镜像（见"修复"）。

### 变更

- 重定向（`>`、`>|`、`>>`）写入命令输出时带上末尾的换行。支持 `echo -n`。
- 后台线程每 `VFS_CHECKPOINT_DEAD_LETTER_RETRY_SECONDS`（默认 60 秒；设为 `0` 则只能靠 `retry_dead_letter_workspace`）重试一次死信里的 workspace，保存成功后它就离开死信列表。`list_dead_letter_workspaces()` 的条目带有 `auto_retries`。
- `enter_host_mode`（以及 `run` / `agent_session` 结束时切回 `host`）现在先切换、后落盘，一次落盘同时保存 agent 的修改和模式，之后镜像里没有未保存的内容。进入 agent 模式仍然是先落盘再切换。
- 在 PostgreSQL 上，被另一个未结束的事务挡住的落盘（初始化还没提交、请求持有行锁）在 `VFS_CHECKPOINT_BLOCKED_GRACE_SECONDS`（默认 600，设为 `0` 恢复原来的行为）内重试而不计入死信次数。此前宿主在 `ensure()` 之后超过约 8 秒才提交，workspace 就会进入死信。

### 修复

- **Redis 存储，同时有超过 64 个未保存的文件**：一次落盘最多保存 64 个节点。一轮落盘之后如果还有节点没保存，Redis 里的镜像只按这些节点重写：这一轮刚保存的文件在 Redis 里退回到之前的内容；上次保存之后新建的文件仍是临时 id，而目录索引里已经是新 id，于是该目录下的所有路径都会报 `KeyError`。现在每一轮落盘之后都完整写入镜像。
- **多个进程共用一个 Redis**：进程第一次对某个它没见过的 workspace 发起调用时，会用数据库内容重建镜像并写回，丢掉未保存的修改，并把访问模式重置为 `host`。镜像有未保存修改时重启进程也会如此。现在这种进程直接使用正在用的镜像。
- **失败的落盘每 0.2 秒无限重试**：后台线程先判断"还有未保存的修改"，后判断"失败"，所以失败的写入从不计数、不退避、也不会进入死信，而每次重试都占着 workspace 锁。现在失败会计数，并按递增的间隔重试，与文档一致。
- 一个后台线程失败时，另一个正在等 workspace 锁的后台线程不再紧接着重试；此前这会让请求等锁的时间超过 `VFS_REDIS_LOCK_WAIT_SECONDS`。
- 队列条目丢失的 workspace（取走它的进程在保存前退出）此前一直不会被保存，直到有人调用 `flush()`。现在后台线程会在 `VFS_CHECKPOINT_ORPHAN_SECONDS`（默认 15 秒）后把它放回队列。
- 解释器退出时，后台线程会写完正在进行的落盘（最多 `VFS_CHECKPOINT_EXIT_WAIT_SECONDS`，默认 5 秒），不再把 workspace 锁留在 Redis 里直到过期。

### 性能

- 使用 Redis 存储时，切换访问模式、切换工作目录、更新引导状态只写元数据键，不再写入所有文件；没有改动任何内容的命令什么都不写，此前只要有未保存的修改就会把整个 workspace 写回一遍。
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
