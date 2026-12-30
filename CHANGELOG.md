# Changelog

## Unreleased

### Added

- **The default `background` mode now commits pending writes to SQL.** With the built-in models, Redis and PostgreSQL or file-backed SQLite, each workspace has a manifest in `virtual_background_writes`. Large backlogs store individual pending nodes in `virtual_background_nodes`. Checkpoints apply changes to the main tables. Choose `durability="sync"` for immediate updates to those tables. Both modes use independent connections, check SQL when loading workspaces and recover retained history and named agents after Redis loss.
- **A command and its log commit together.** Every returned result includes a positive `command_id`, including reads and nonzero exits. Both modes now pay for a SQL transaction per command and bypass asynchronous logging. Built-in SQL logs keep the newest `VFS_COMMAND_LOG_MAX_ENTRIES` commands per tenant and workspace across all sessions (default `10000`, `0` for unlimited). Check `WorkspaceDurabilityError.committed` before retrying.
- **Both modes support bounded change replay.** `workspace.read_changes` and `workspace.deliver_changes` can read committed events before background checkpoints. Deduplicate by `event_id`. Live listeners and Redis Pub/Sub remain best effort. Each workspace retains the newest `VFS_CHANGE_JOURNAL_MAX_EVENTS` events (default `10000`, `0` for unlimited). A lagging consumer receives `ChangeHistoryExpired`. Use `workspace.recover_change_cursor` to resume a named consumer explicitly.
- **Versioned Redis shards** reduce transfers for workspaces with at least `4096` nodes using the built-in model. New writes selectively compress node and path shards. Cold reads still fetch all shards but decode them on access. `VFS_REDIS_SHARD_MIN_NODES` and `VFS_REDIS_SHARD_CACHE_BYTES` control sharded writes and local reuse.
- **Interrupted background checkpoints can resume.** The SQL receipt lets the next worker reuse committed node IDs. The final batch removes the pending recovery record. Replaying a checkpoint leaves command logs and events unchanged.
- **Upgrade all processes together.** Pause writes, flush with the old configuration, stop old workers and install the six additional tables before running either mode. To import eligible history and agent state, keep the complete Redis snapshot and run the first `workspace.ensure(db)` in sync mode. Earlier events are not backfilled. Follow the [upgrade guide](docs/api-upgrade-guide.md) before rollout or downgrade.
- **`command ls` and `command grep`** opt out of the agent defaults for one call. Use `command ls` to hide dotfiles and sort by name, or `command grep -rn needle docs` to select recursion and line numbers explicitly. Both are virtual commands. Plain `ls` and `grep` keep their defaults.
- **`awk` runs whole programs:** several rules, `BEGIN`/`END`, variables, arrays, arithmetic, `if`, loops, `printf`, `-v name=value`, and the string and number functions. It was print-only plus three fixed forms. Files, commands, `getline`, own functions and `RS` inside a program are refused by name. A program stops at the search time budget (`VFS_SEARCH_TIME_BUDGET_SECONDS`) and when a text or its output passes `VFS_MAX_FILE_BYTES`. Computed numbers that are not whole print with six significant digits, as in a real `awk`.
- **`grep -b` / `rg -b`** show the byte offset of the line, or with `-o` of the match.
- **MCPMark in the model benchmark:** `python -m benchmarks.agent_tasks --suite mcpmark` runs the 40 filesystem tasks of MCPMark in the virtual shell, scored by its own verification scripts. The data is downloaded once with `python -m benchmarks.agent_tasks.mcpmark`. See `docs/model-benchmark.md`.
- **Several agents on one workspace.** `run`, `bash`, `agent_session` and `run_virtual_bash` accept `agent="name"`. Each name has its own working directory and task guidance. Calls without a name share one directory. The workspace lock serializes commands and host writes. An agent whose directory was removed returns to `/workspace`.
- **`cmd || other`** runs `other` only when `cmd` failed, and chains with `&&` and `;` as in a shell. It used to be a parse error except for `|| true`, `|| :`, `|| help` and `|| echo text`; those four keep their behaviour and artifacts.
- **Groups:** `( a; b )` and `{ a; b; }` run their commands as one step, and may be followed by `| cmd`, `> file` or `>> file`. A `cd` inside `( ... )` does not outlive the group. Control flow inside a group is still refused before anything runs.
- **`awk`**, in exactly these forms beyond `print`: `{gsub(/re/, "text"); print}` (and `sub`, `&` for the match), `{n[$3]++} END {for (k in n) print k, n[k]}` (or `n[$1] += $2`), and `{s += $2} END {print s}`. Keys come out in the order they were first seen.
- **`find -printf`** with `%p`, `%P`, `%f`, `%h`, and **`find -type l`**, which matches nothing because the workspace has no links, so `-type f -o -type l` is the files.
- **`test` and `[ ... ]`** with `-e`, `-f`, `-d`, `-s`, `-n`, `-z`, `=`, `!=` and a leading `!`: exit 0 or 1 and no output, for `test -f log && cat log || echo missing`.
- **`mv -t DIR SOURCE...`** and `cp -t DIR SOURCE...`.
- **Performance benchmark:** `python -m benchmarks.performance` times 18 commands in the virtual shell and in bash, measures larger workspaces and several threads, and compares the behaviour of 77 commands on both sides. See `docs/performance-benchmark.md`.

### Changed

- Before creating or rebuilding a mirror, commit or roll back any edits to the workspace row’s `metadata_json`. If SQLAlchemy still tracks pending metadata changes, `ensure(db)`, `bootstrap_snapshot(db)` and `refresh(db)` raise `WorkspaceNotCommittedError` to protect those edits.
- `refresh(db)` rebuilds from committed rows under the workspace lock. If reading or rebuilding the replacement fails, the original mirror remains available.
- **Breaking: commit the workspace row before `ensure()` / `bootstrap_snapshot()`.** Setup no longer writes through the session you pass. The directories, seed files and shell session are inserted and committed on a connection of the library's own, and the workspace is published only after that commit. A workspace row that connection cannot see raises `iruka_vfs.WorkspaceNotCommittedError`. Setup is therefore no longer rolled back with the request, and `flush()` works straight after `ensure()`. See "Setup commits on its own connection" in the upgrade guide.
- With that, a live workspace always has committed rows behind it, and what existed to cope with the opposite is removed: the wait for the request's commit (`VFS_SETUP_COMMIT_GRACE_SECONDS`), the process heartbeat in the state store (`VFS_PROCESS_HEARTBEAT_SECONDS`), writing lost rows again from the live workspace (`restore_nodes` / `restore_session` are no longer called), and command logs waiting for their shell session (`VFS_COMMAND_LOG_RETRY_SECONDS`).
- **A background checkpoint reports missing rows.** `flush()` returns `False` and logs `WorkspaceRowsMissing`. Repeated failures move the workspace to the dead-letter list.
- On PostgreSQL a checkpoint that fails on a foreign key (23503) now counts as a failure; only a row-lock timeout (55P03) is still retried without counting.
- **Access modes are gone.** A workspace no longer has a `host` or an `agent` mode, and nothing raises `PermissionError` for being in the wrong one: `bash` needs no `enter_agent_mode`, and `write`, `edit`, `restore` run while agents work, between two commands. `enter_agent_mode`, `enter_host_mode`, `set_workspace_access_mode` and `get_workspace_access_mode` remain as deprecated calls that warn; the first three save (unless `flush=False`), the last answers `"host"`. `virtual_access_mode` is no longer written to the workspace metadata and an old value is removed at the next `ensure`.
- In background mode, **`run` and `agent_session` request one checkpoint at the end**. The old mode switch also triggered a save before the first command. Host `write`, `edit` and `restore` now leave the checkpoint to a worker or `flush()`. The built-in persistent profile still commits each change to SQL before returning. If the final save raises after a body that raised, the body's exception includes the save error as a note. After a successful body the save error propagates. The log line is `saving the workspace after <action> failed`, replacing `workspace mode recovery failed`.
- `workspace.run` no longer pays for two mode switches. With in-memory repositories, one command with nothing to save takes about 0.12 ms on local memory (was 0.44) and 4.5 ms on Redis (was 27).
- **`find` prints paths the way the start was written**, as the real one does: `find src` gives `src/app.py`, `find .` (or no path) gives `./src/app.py`, and only an absolute start gives absolute paths. It always printed absolute paths, so `find chapters -name '*.md' | sed 's#^chapters/##'` changed nothing. `-path` is matched against the printed form. `find -delete` still reports the absolute paths it removed. A host that reads paths out of the stdout of a `find` with a relative start now gets relative ones.
- `python`, `perl`, `sh`, `bash`, `node` and the like are refused with the commands to use instead, not just "Try: help".
- Process substitution `<( ... )` is refused with its own parse error (`unsupported_process_substitution`); it used to be read as a file named `(sort`.
- A host that matched on the `unsupported_or_fallback` parse error will no longer see it for an ordinary `|| command`.
- Following from the single scan of the command line: `cmd > out 2>&1` is accepted; `cat a || cat <<EOF` and `cat <<EOF > a && echo ok` (commands after a heredoc on its first line) run as chains; a group may span lines; a here-string may be followed by a pipe (`grep x <<< 'text' | sort`); `ls & pwd` is refused as `unsupported_background` instead of passing `&` and `pwd` to `ls`; a `( ... )` in the middle of a command is refused as `unsupported_group_position`.
- Inside double quotes `\$` and `` \` `` now give `$` and a backtick, as in a shell; the backslash used to stay in the text.
- **`mv` replaces an existing file**, as a shell does, so `sed ... f > f.tmp && mv f.tmp f` works. The replaced text stays in the file history (`workspace.history` / `restore`). `mv -n` keeps the existing file. Moving a directory onto a file, or anything onto an existing directory of the same name, is still refused. `cp` and `>` still refuse to replace a file.
- Internal code no longer calls through `iruka_vfs.service`: every function imports what it uses from the module that defines it. The module and its underscore aliases remain for hosts that read them, but replacing one (`service._write_file = ...`, `patch.object(service, "run_virtual_bash")`) no longer changes what the package itself calls. Patch the defining module instead, for example `iruka_vfs.integrations.agent.shell.run_virtual_bash`.

### Fixed

- **Closing a durable workspace now saves all batches.** If saving fails or a concurrent write is still pending at release, `close(db)` raises and keeps the live state. A checkpoint also reports failure when a file row it needs to update is missing.
- **A saved move or deletion of a seed file survives reopening.** SQL repositories can persist a name swap or a deletion followed by recreation at the same path in one checkpoint. Redis updates to file contents no longer bring back deleted files.
- **Workspaces with the same tenant and ID in different databases stay separate.** A new handle used only for saving needs `workspace.flush(db)` on its first call. Once bound, `flush()` and `on_change` use only that database.
- **File size, node count and total byte limits also apply to initial files and later seed additions.** Writes measure growth in UTF-8 bytes, even when the character count stays the same.
- **`cp a d && rm a` stops at the copy if `d/a` exists.** `cp -t` and `mv -t` require an existing directory. `rm`, `rmdir` and the source of `mv` reject paths ending in a `.` or `..` component.
- **`find` short-circuits in NOT, AND, OR precedence order and allows one final action.** `find . -name a -o -name b -delete` deletes only matches for `b`. To select both, use `find . \( -name a -o -name b \) -delete`. Unsupported expressions fail before the action runs.
- `find -print0 | xargs -0` uses NUL separators to preserve newlines in filenames. `grep -F` accepts literal strings that resemble nested regex repetitions.
- Local mirrors maintain directory indexes and byte counts incrementally. Redis directory reads and outlines use one consistent snapshot. Built-in node objects are created on demand.
- For configurations still using asynchronous command logging, the SQLite log writer now tries a busy file three times before dropping a batch. Other write errors still drop the batch immediately.
- **Named character classes** (`[[:space:]]`, `[[:digit:]]`, `[[:alpha:]]`, …) work in `grep`, `rg`, `sed` and `awk`. They were taken for a set of letters, so the pattern matched nothing and no error was shown. The letters are the ASCII ones, as in `tr`. A class that does not exist, or `[:space:]` with one pair of brackets, is an error.
- **`ls -l` shows the size in bytes,** like `wc -c`. It showed the number of characters, which is less for text that is not ASCII.
- **In-memory repositories with several threads:** a command could raise `dictionary changed size during iteration` while another thread added files to another workspace. Rows are now added under the lock, and searches go over a copy.
- **`head` and `tail` with several files** take the lines from each file, under a `==> name <==` header; `-q` leaves the header out. They used to treat the files as one text, so `head -n 1 a b` silently left out `b`.
- **`find` exits 0 when it finds nothing**, as the real one does, so `find ... && next` goes on. It used to exit 1.
- **`grep` / `rg` on a single file** print the matching lines without the path, and the line number only with `-n`, so `grep x f | cut -d, -f3` cuts the right column. `-H` brings the path back. Directories and several files still give `path:line:text`.
- **`grep -c`** also names the files without a match, with a `0`; `rg -c` leaves them out, as the real one does.
- **With the database repositories, `rm` raised `InvalidRequestError` and nothing was ever deleted from the database.** The same went for `rmdir`, `find -delete` and `mv` onto an existing file. The command tests all ran on the in-memory repositories, which took another path. A removal is now recorded in the live workspace and the rows are deleted by the save, on the library's own connection, like every other change; a custom `NodeRepository` may offer `delete_nodes` (without it each row is loaded and deleted through the save's session).
- `mv` no longer writes the moved row through the request session as well. That write sat in the request's transaction as a row lock the save could then wait on.
- **`flush()` returned `True` with changes still unsaved** when more than 64 files had changed: it wrote one batch and left the rest to the background worker. It now keeps saving and returns `False` if work remains at the pass limit.
- A save failed on the foreign key when the unnamed caller had moved into a directory made since the last save, or when the directory its saved session named was removed by another agent. The session row now gets the new directory's id, or `/workspace`.
- **`patch --unified` and `edit --find` / `--replace` accept a value that starts with `--`.** The word after one of these options was taken for another option, so a unified diff written in the argument (its first line is `--- a/file`) was refused with "require either --unified …", and `edit f --find '--quiet' --replace '--verbose'` with "require --find and --replace".
- **`mv a a`** said "redirect: file already exists … rerun the same command with >|", advice that does not apply to `mv`. It now says the two are the same file.
- The benchmark counted a chain that ends in a search with no match (`cat f; rg word f`, exit code 1, nothing on stderr) as a failed command.
- **A pipe stopped at the first command that exited non-zero**, even when that was only a status: `diff a b | grep '^>'` returned the whole diff unfiltered, and `grep word f | wc -l` returned nothing with exit code 1 where a shell prints `0`. The rest of the pipe now runs when the command printed no error, and the last command decides the exit code. A command that fails with a message (`cat missing | wc -l`) still stops the pipe with that message and its exit code.
- **A quoted operator was taken for an operator** when it was a whole argument: `grep '|' file` ran as a pipe, `echo '>' x` created the file `x`, and `echo '2>&1'` lost its argument. Quoted text was also checked as syntax or rewritten: `grep 'a || b' f` and `grep '&>' f` were refused, `echo 'a << b'` asked for a heredoc terminator, `echo 'a 2>/dev/null b'` lost those words, and `echo 'x;y' && cat <<EOF` was cut at the quoted `;`. The command line is now scanned once into tokens (`iruka_vfs/shell_lexer.py`) and every later step works on those.
- **`mv file dir/` when `dir/file` already existed** reported success while the existing file kept its content. It now replaces the file like any other `mv` onto a file.

## 0.3.0

### Upgrading from 0.2.x

- **Removed, as announced in 0.2.1:** `workspace.access_mode()`, `workspace.write_file()`, `workspace.tree()`, `create_workspace_handle()` and `VirtualWorkspaceHandle`. A call now raises `AttributeError`, an import `ImportError`. Use `workspace.write(db, path, content, overwrite=False)` (raises `FileExistsError` where `write_file` returned a conflict payload), `workspace.file_tree(db)` or `workspace.ensure(db, include_tree=True)["tree"]`, `create_workspace()` and `VirtualWorkspace`; `access_mode()` has no replacement. `docs/api-upgrade-guide.md` has the full table. Run your suite on 0.2.3 with `-W error::DeprecationWarning` first to find the calls.
- **`stdout` of `cat`, `head`, `tail`, `sed`, `tr` and `tee` keeps the final newline of the text.** Code that compares it with an exact string, or splits it on `"\n"`, sees one more `\n`; `splitlines()` is unaffected.
- **Agent commands that used to run are refused:** a line with `$NAME` outside single quotes, and any command containing `for`, `while`, `if` or another control word. See "Changed" below.
- `wc FILE` without options prints three numbers and the path, not the line count alone.

### Added

- **Model benchmark** (`benchmarks/agent_tasks`, not part of the package): 26 file tasks a model solves through the virtual shell, scored on pass rate, clean rate and the kinds of failed commands. Providers: Anthropic (official SDK), OpenAI, OpenRouter, DeepSeek and any OpenAI-compatible endpoint; a reference run needs no model. Every task's reference solution is run by the test suite, so the tasks cannot fall behind the command set. See `docs/model-benchmark.md`.

- **Shell forms models reach for first**, found by running the model benchmark: `printf <format> [args...]` (`%s %b %d %i %f %%`, `\n` and `\t`; like the real one it prints no newline unless the format has one), `find -maxdepth <n>`, `-i` for `grep` and `rg`, and `-r` / `-R` for `grep`, which already searched directories recursively.

- **Directories and batches of files.** `rm` takes several paths, `-r` for a directory with its content and `-f` for paths that may not exist; `rmdir` removes an empty directory. `mv` moves and renames directories, and several sources into an existing directory. `cp -r` copies a tree, `cp a b dir/` several files. An unquoted `*` or `?` in an argument is expanded to the matching paths (`**` crosses directories), so `rm /workspace/tmp/*.log` and `wc -l src/*.py` work; a quoted one is passed as text. `ls` takes `-R`, `-a`, `-1`, `-d` and several targets. Refused on purpose: removing `/workspace` itself, removing the directory the shell is in, moving or copying a directory into itself, and `cp` onto an existing file.
- **Text processing.** New commands `uniq`, `cut`, `tr`, `diff` (only the differing lines, `-u` for the unified form; exit code 1 means "different"), `tee`, `nl`, `rmdir`, `true`, `false`. `sort` has `-r -n -u -f -k -t`, `wc` has `-l -w -c -m` and prints lines, words and bytes without options like the real one, `cat` has `-n` and `-A` (which shows whether a file ends in a newline). `sed` covers `s/old/new/[g]` with any delimiter, `d`, `p`, `a`, `i`, `c`, `q`, line and `/regex/` addresses, `-n`, `-E`, `-e` and in-place `-i`. `awk` covers the field-printing forms (`awk -F, 'NR > 1 && $3 >= 30 {print $1, $2}'`) and says so for anything else. `grep` and `rg` gain `-w -o -x -E -F -h -q -L -e -m -A -B -C`, `--include` / `--exclude`, and for `rg` `-g`, `-t` and `--files`. `find` gains `-iname`, `-path`, `-mindepth`, `-not`, `-empty`, `-delete` and `-exec … {} +`. `xargs -I {}` and `-n 1`, `tail -n +N`, `head -n -N`, `echo -e`, `basename PATH SUFFIX`.
- **Shell syntax.** A command may span several lines, one command per line. Commands, and further heredocs, may follow a heredoc's terminator. `command < file` reads the file as input. `2>&1` is accepted everywhere, and before a pipe it hands the error text to the next command. `|| echo <text>` joins the accepted fallbacks.

### Changed

- A shell variable (`$NAME`, `${NAME}`) outside single quotes is a parse error. It used to be passed on as that literal text, so `rm -rf $DIR/tmp` looked for a path named `$DIR`.
- `for`, `while`, `if` and the other control words are refused as a whole command with `unsupported_control_flow`, before anything runs; the error points at globs and `find -exec`.
- `$(...)` and backticks inside single quotes are text, as in a shell, and no longer refused.
- `wc FILE` prints lines, words and bytes; it printed only the line count. `wc -l` is unchanged.
- `grep -n` on piped input numbers the lines of the input; it numbered the matches 1, 2, 3.
- **`cat`, `head`, `tail`, `sed`, `tr` and `tee` return the text with its end as it is.** `cat f` gives `"a\nb\n"` for a file that ends with a newline and `"a\nb"` for one that does not; before, both gave `"a\nb"`. Models read the missing newline as "the last line is unterminated" and appended with `printf '\nline' >> f`, which left a blank line. A host that compares `stdout` of these commands with an exact string now sees the final newline; commands that print lines (`ls`, `grep`, `find`, `wc`, `echo`, …) are unchanged, and in a chain only the last command's end is kept.

### Fixed

- **A count through a pipe was one too low.** A command's output is kept without its final newline, and the next command in a pipe received it that way, so `grep -n TODO file | wc -l` answered 1 for two matching lines, with exit code 0. A piped command now receives whole lines (`echo -n` still sends none).
- **An error inside `find -exec` passed for "no match".** `find … -exec grep -P TODO {} \;` uses an option `grep` does not have here; the error was dropped and the command returned nothing with exit code 0. Only a `grep`/`rg` that exits 1 without a message counts as no match now; anything else stops the `find` and is reported.
- **A heredoc could not write text containing a backtick, `$(` or `||`.** The body was checked for shell syntax like the command line, so Markdown with code spans or a Python docstring was refused as "command substitution". The body is content: with a quoted delimiter (`<<'EOF'`) it is written as given. With an unquoted delimiter a body containing `$(` or a backtick is still refused, since nothing would be expanded, and the error now says to quote the delimiter.
- **`cat a b` put an empty line between the files.** The contents were joined with a newline although each already ended in one, so `cat a b > c` wrote a file with a blank line in it and `cat a b | wc -l` counted one line too many. Files are now concatenated as they are.
- **A command of several lines ran as one.** `pwd` and `ls` on two lines ran `pwd ls`; a command after a heredoc's terminator was refused. Each line is a command now.
- `ls a b` listed only the first target. `echo -e 'a\nb'` wrote `-e a\nb`. `2>&1` was refused although the error message recommended it.
- **Command logs of commands run before the setup commit were dropped.** A log row points at the shell session, which other connections cannot see until the request that called `ensure()` commits; the log writer's insert failed on the foreign key and the batch was thrown away, including the logs of other workspaces in it. Such logs now wait in memory and are tried again every second for up to `VFS_COMMAND_LOG_RETRY_SECONDS` (default 120, at most 2000 logs), and a batch that fails this way is written session by session, so only the logs of the missing session wait. PostgreSQL only: SQLite does not check foreign keys unless asked to.

### Tests

- The exit hook that lets a running checkpoint finish, and the worker handing its entry back at exit, are now covered.
- The SQLite engines of the test suite and of `examples/standalone_sqlite_demo.py` check foreign keys.
- No test calls the deprecated `write_file()` any more, apart from the one that checks its warning.

## 0.2.3

### Fixed

- **A save could be reported while nothing was in the database.** As long as the transaction that set a workspace up was not committed, or after it was rolled back with the process still running, a checkpoint of changes to existing files updated rows that were not there. That changes nothing and raises nothing, so `flush()` returned `True` and the mirror was marked clean. The change then never reached the database, even after the commit, until the same file was written again. A checkpoint now checks that the rows exist before it writes: while they are missing `flush()` returns `False`, the changes stay unsaved, and the checkpoint is retried without counting as a failure (logged once at WARNING). This also happened in the ordinary order `ensure` → write → commit when the background checkpoint ran before the commit.
- **Setup rolled back by a process that keeps running is written again.** Until now only a creator that had stopped reporting in was covered. Rows still missing `VFS_SETUP_COMMIT_GRACE_SECONDS` (default 60) after a checkpoint first missed them are written again from the mirror, under the ids already in use. A transaction that is in fact still open holds the same primary keys, so the insert fails instead of duplicating the tree.

### Upgrading

- `flush()` before the commit that follows `ensure()` / `bootstrap_snapshot()` now returns `False` in every case, not only when new files were created. Commit first, then flush.
- Repositories without `restore_nodes` / `restore_session` cannot recover a rolled-back setup; `flush()` then keeps returning `False` with the reason in the log, instead of `True`.

## 0.2.2

### Fixed

- **Several processes setting up one new workspace at the same moment each built it.** Every one of them saw no mirror, created the tree and a shell session in the database, and the mirror stored last replaced the others together with what had been written to them. Four processes left four trees and four sessions in the database and lost lines. `ensure` and `bootstrap_snapshot` now hold the workspace lock while they build the mirror; the others wait (up to `VFS_BOOTSTRAP_LOCK_WAIT_SECONDS`, default 120, then `TimeoutError`) and use the mirror that was built.
- **A workspace whose creator ended before committing could never be saved.** Its mirror stayed live in Redis and worked for whoever took it over, but pointed at rows that had been rolled back, so every checkpoint failed. The mirror now names the process that built it until a checkpoint has seen its rows in the database. If the rows are missing and that process no longer reports in (`VFS_PROCESS_HEARTBEAT_SECONDS`, default 10; gone after three missed beats), the checkpoint writes them again from the mirror, under the ids already in use. Needs repositories with `restore_nodes` / `restore_session` (the SQLAlchemy and PostgreSQL ones have them).
- **A new directory holding more new files than one checkpoint batch (64) could never be saved.** The batch took the newest nodes first, so the directory never arrived in a batch with its files and each checkpoint failed with "flush could not remap temporary parent ids". Batches now put new directories before their contents.

### Changed

- `workspace.flush(db)` accepts the request session. A process that has made no other workspace call yet (a worker that only saves) can now flush; before, `flush()` returned `False` there without a word.
- A `flush()` that returns `False` logs a WARNING with the reason on `iruka_vfs.service_ops.file_api`.

## 0.2.1

### Upgrading from 0.2.0

- **A redirect now ends the output with a newline**, as a shell does. `echo a >> f` twice gives `a\na\n`; before it gave `aa`. Files written by `echo … > f`, `grep … > f` and the like gain a final newline. `cat` and heredocs copy content unchanged, and `echo -n` writes none. Code that compares such files byte for byte needs the newline.
- **Dead letters now occur and clear on their own.** A failed checkpoint used to be retried for ever (see Fixed); it is now dead-lettered after `VFS_CHECKPOINT_MAX_FAILURES` failures, about 4 seconds, and retried every `VFS_CHECKPOINT_DEAD_LETTER_RETRY_SECONDS` (default 60) until it is saved. Alerting on `list_dead_letter_workspaces()` may fire during a short database outage.
- With several processes on one Redis, upgrade all of them: an older process still overwrites a live mirror on its first call (see Fixed).

### Changed

- A redirect (`>`, `>|`, `>>`) writes the command's output with its final newline. `echo -n` is supported.
- The background worker retries dead-lettered workspaces every `VFS_CHECKPOINT_DEAD_LETTER_RETRY_SECONDS` (default 60; `0` leaves it to `retry_dead_letter_workspace`). A workspace leaves the dead-letter list once it is saved. `list_dead_letter_workspaces()` entries carry `auto_retries`.
- `enter_host_mode` (and the switch back to `host` at the end of `run` / `agent_session`) now switches first and saves afterwards, so one checkpoint covers the agent's changes and the mode, and the mirror is left with nothing unsaved. Entering agent mode still saves before it switches.
- On PostgreSQL, a checkpoint blocked by another open transaction (an uncommitted bootstrap, a row lock held by the request) is retried without counting towards the dead-letter limit for `VFS_CHECKPOINT_BLOCKED_GRACE_SECONDS` (default 600; `0` restores the previous behaviour). Before, a host that committed more than about 8 seconds after `ensure()` found its workspace dead-lettered.

### Fixed

- **Redis store, more than 64 unsaved files at once**: a checkpoint saves at most 64 nodes per pass. After a pass that left some nodes unsaved, the mirror in Redis was rewritten from those nodes only: files saved in that pass went back to their previous content in Redis, and files created since the last save kept their temporary id while the directory index named the new one, so every path under their directory failed with `KeyError`. The mirror is now written whole after each pass.
- **Several processes on one Redis**: the first call on a workspace from a process that had not seen it rebuilt the mirror from the database and stored it, dropping unsaved changes and resetting the access mode to `host`. The same happened in a process restarted while a mirror had unsaved changes. Such a process now uses the live mirror.
- **Failed checkpoints were retried every 0.2 s without limit**: the background worker looked at "still unsaved" before "failed", so a failed write was never counted, never backed off and never dead-lettered, and each retry held the workspace lock. Failures are now counted and retried with a growing delay, as documented.
- A worker that was waiting for the workspace lock while another one failed no longer tries again immediately, which could keep requests out of the workspace for longer than `VFS_REDIS_LOCK_WAIT_SECONDS`.
- A workspace whose queue entry was lost (the process that took it exited before saving) stayed unsaved until someone called `flush()`. Workers now put such workspaces back after `VFS_CHECKPOINT_ORPHAN_SECONDS` (default 15).
- At interpreter exit the checkpoint worker finishes the write in progress (up to `VFS_CHECKPOINT_EXIT_WAIT_SECONDS`, default 5) instead of leaving the workspace locked in Redis until the lock expires.

### Performance

- With a Redis store, a change of access mode, working directory or guidance state writes only the metadata key, not every file; a command that changed nothing writes nothing, where it used to write the whole workspace back whenever unsaved changes were pending.
- With a Redis store, checking the access mode, whether a mirror exists and whether it has unsaved changes reads a small metadata key instead of the whole workspace; a flush with nothing to save does no work; a change no longer loads the workspace once before taking the lock and again after.
- With a Redis store and the default `guidance="full"`, the outline and path hints attached to each command result loaded the whole workspace once per listed file. They now load it once.
- On a 201-file, 500 KB workspace (Redis, median): `cat` with full guidance 142 ms to 7 ms and with compact guidance 9 ms to 4.4 ms; `workspace.run` with full guidance 262 ms to 30 ms and with compact guidance 94 ms to 27 ms; `workspace.append` 16 ms to 7 ms. On 1,001 files (2 MB): `cat` 39 ms to 15 ms, `workspace.run` 279 ms to 65 ms.

### Added

- `scripts/bench_operations.py` times the common operations against the local or the Redis store; it needs no database.
- State stores gain `peek_workspace` (`WorkspacePeek`: ref, metadata, dirty). A store supplied by the host that does not have it keeps working through `get_workspace_mirror`.

## 0.2.0

### Upgrading from 0.1.0

- **Install the Redis client explicitly.** `redis` is now an optional dependency. Environments that use the `persistent` or `ephemeral-redis` profile need `pip install "iruka-vfs[redis]"`; without it those profiles raise a `RuntimeError` that names the extra. The `postgres` extra installs psycopg 3.
- **Commit the request session after `ensure()` / `bootstrap_snapshot()`**, before the first command. See "Request transactions and checkpoints" in the README.
- **Limits are on by default**: 8 MiB per file, 10,000 nodes and 64 MiB per workspace, capped command output and outline. A write over a limit raises `WorkspaceLimitError` from the host API and exits 1 from a shell command. All are `VFS_*` environment variables.
- **Access mode is persisted by the checkpoint**, not through the request session. Read straight from the database, `metadata_json["virtual_access_mode"]` is current after `flush()`.
- **A write is checkpointed 0.2 s later**, not at once (`VFS_CHECKPOINT_DEBOUNCE_SECONDS`). Call `flush()` where you need it saved now.
- **Idle Redis mirrors expire** after 7 days when they have no unsaved changes (`VFS_REDIS_MIRROR_TTL_SECONDS`, `0` = never); they are rebuilt from the repository on next use.
- `access_mode`, `write_file`, `tree`, `create_workspace_handle` and `VirtualWorkspaceHandle` are deprecated and will be removed in 0.3.

### Added

- Converged workspace API: `run`, `agent_session`, `write`, `edit`, `append`, `read_file`, `read_directory`, `file_tree`, `bootstrap_snapshot`, `refresh`, `flush`, `close`.
- `workspace.append` for live feeds alongside a running agent, `workspace.close` for teardown, and the `tail` command.
- File history and restore: `workspace.history`, `workspace.restore`.
- Change notifications: `workspace.on_change`, `iruka_vfs.add_change_listener`, and a Redis pub/sub channel (`iruka_vfs.workspace_changes_channel()`).
- Dead-letter API: `iruka_vfs.list_dead_letter_workspaces`, `iruka_vfs.retry_dead_letter_workspace`.
- `guidance="compact"` for smaller command results; failed commands are logged at ERROR.
- Several databases in one process: checkpoints and command logs go to the database each workspace belongs to.
- CI on Python 3.11 to 3.13, with PostgreSQL and Redis integration jobs.

### Fixed

- On PostgreSQL, a request and a checkpoint could wait on each other for ever: the request held a row lock on the workspace row (written on every mode switch, flushed by `autoflush`) and waited for the workspace lock, while the checkpoint held that lock and waited for the row. Mode switches no longer write through the request session, and a checkpoint gives up a row-lock wait after `VFS_CHECKPOINT_DB_LOCK_TIMEOUT_MS` and is retried.
- With a Redis store, `flush()` could return `True` without saving anything.
- A mirror is written to Redis atomically, and the workspace lock is renewed before each write; a write after the lock expired is refused (`WorkspaceLockLostError`) instead of overwriting another caller.
- Nodes created and then checkpointed kept their temporary ids in the dirty sets.
- A checkpoint between the steps of a host write could fail with `invalid virtual parent`.
- After `configure_vfs_dependencies` was called again, the previous background workers kept running, and the command-log worker kept writing through the previous repositories.
- A node that is its own ancestor made path lookups spin for ever while holding the workspace lock; it now raises `WorkspaceTreeCorruptError`.
- Command logs that could not be written were dropped silently; they are now reported at WARNING.

### Performance

- With a Redis store, reads made while the workspace lock is held reuse the mirror already loaded. On a 201-file, 500 KB workspace: `grep -l` over 200 files 785 ms to 15 ms, `cat` 24 ms to 9 ms, `workspace.append` 162 ms to 16 ms, `workspace.run` 385 ms to 94 ms.
- A burst of writes is checkpointed once instead of once per write, and a caller waiting for the Redis lock retries every 10 ms instead of every 100 ms.

### Housekeeping

- `datetime.utcnow()` is no longer used (about 1,900 deprecation warnings per test run).
