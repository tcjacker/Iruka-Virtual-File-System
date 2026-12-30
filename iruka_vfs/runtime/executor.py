from __future__ import annotations

from datetime import datetime
import re
from pathlib import PurePosixPath
from typing import Any

from sqlalchemy.orm import Session

from iruka_vfs.command_parser import group_end, parse_pipeline_and_redirect_detailed, split_chain
from iruka_vfs.models import VirtualCommandResult
from iruka_vfs.parse_errors import make_parse_error
from iruka_vfs.limits import WorkspaceLimitError, search_time_budget
from iruka_vfs.timeutil import utc_now


HELP_TEXT = """Virtual workspace shell

Supported commands:
- pwd
- cd <path>
- ls [-l] [-a|-A] [-R] [-d] [-r] [-t] [-p] [path...]
  By default ls includes hidden entries and lists directories first with a trailing slash.
  command ls sorts by name and hides dotfiles. Add -A to include them or -p to mark directories.
  ls -l / ls -la show type, size, version, and mtime
- cat [-n] [-A] <file...>   (-A marks each line end with $, to see whether a file ends in a newline)
- nl [-ba] <file>
- find [path] [-maxdepth <n>] [-mindepth <n>] [-type f|d] [-name|-iname|-path <glob>] [-not ...] [-printf <format>] [-delete]
- rg [-i] [-l|-c|-n] <pattern> [path...]   (directories are searched recursively)
  also: -w -o -F -e <pattern> -m <n> -A/-B/-C <n> -g <glob> -t <type> --files
- grep [-i] [-l|-c|-v|-n] <pattern> [path...]   (recursive by default)
  command grep requires -r to search directories and -n for line numbers.
  Both forms accept -d read|skip|recurse or --directories=read|skip|recurse.
  also: -w -o -x -E -F -h -H -q -L -e <pattern> -m <n> -A/-B/-C <n> --include=<glob> --exclude=<glob>
  one file given: matching lines only, add -n for line numbers; otherwise path:line:text
- status
- verify [path...]
- wc [-l] [-w] [-c] [file...]
- mkdir [-p] <path>
- touch <file>
- cp [-r] <source...> <target>
- mv <source...> <target>   (files and directories; replaces an existing file, -n keeps it)
- rm [-r] [-f] <path...>
- rmdir <empty directory>
- head [-n <count>] [file...]
- tail [-n <count>] [file...]   (tail -n +N starts at line N)
- sed -n 'START,ENDp' <file>   (inclusive line range read)
- sed [-i] [-E] 's/old/new/[g]' <file...>   (also Nd, /re/d, Na text, Ni text, Nc text)
- sort [-r] [-n] [-u] [-k <n>] [-t <sep>] [file...]
- uniq [-c] [-d] [-u] [file]
- cut -d <delim> -f <list> [file...]   (or -c <list>)
- tr <set1> <set2> | tr -d <set> | tr -s <set>   (reads piped input or < file)
- awk [-F <sep>] [-v name=value] '[condition] {print $1, $2}' [file...]   (variables, arrays, if, for, printf, string functions)
    also '{gsub(/re/, "text"); print}', '{n[$3]++} END {for (k in n) print k, n[k]}', '{s += $2} END {print s}'; nothing else
- diff [-u] <file1> <file2>   (only the differing lines; -u adds context; exit code 1 means the files differ)
- tee [-a] <file>
- basename <path> [suffix]
- dirname <path>
- edit <file> --find <text> --replace <text> [--all]
- patch --path <file> --find <text> --replace <text>
- patch --path <file> --unified <diff>
- tree
- xargs <command> [args...]
  xargs -I {} <command> ... {} ...   (one run per input line)
- echo [-n] [-e] <text>
- printf <format> [args...]   (%s %d %% and \\n \\t; prints no newline unless the format has one)
- true, false
- test [!] -e|-f|-d|-s <path>   (also [ -f <path> ]; prints nothing: use it before && or ||)
- help

Shell syntax:
- Several commands: one per line, or joined with ; or &&
- Pipes: cmd | cmd.  Input from a file: cmd < file
- An unquoted * or ? in an argument is expanded to the matching paths (** crosses directories)
- cmd || other runs other only when cmd failed; 2>/dev/null and 2>&1 are accepted
- ( a; b ) and { a; b; } group commands, and may be followed by | cmd or > file
- Text in quotes is never an operator: grep '|' file, echo 'a > b'
- Not supported: variables ($NAME), $(...), backticks, for/while/if, functions, python, git

Discovery tips:
- When the target path is unknown, use: find /workspace -name <file> -> cat -> edit/patch
- Use find /workspace -name brief.md when you know the filename but not the path
- Reuse exact paths from workspace_bootstrap or unique_filename_index before guessing /workspace/<file>
- find also supports a limited -exec form, for example: find /workspace -type f -exec grep -l TODO {} \\;
- Use tree when you need the top-level directory layout
- Each bash result also includes workspace_outline, workspace_bootstrap, and unique_filename_index for path discovery
- Use status to inspect tracked changed paths / pending verification, and verify to read back pending files

Write rules:
- All writes must stay under /workspace
- > creates or writes a file but does not overwrite an existing file
- >| overwrites an existing file explicitly
- >> appends to an existing file
- When rewriting an existing file after reading it, prefer >| directly
- Limited heredoc is supported, for example: cat <<'EOF' > /workspace/file ... EOF
- With a quoted delimiter (<<'EOF') the body is written exactly as given, backticks and $(...) included
- More commands, and more heredocs, may follow a heredoc's terminator line; each runs in turn
- edit / patch also accept heredoc input for existing-file rewrites
- cp and tee do not replace an existing file; sed -i, edit and patch change files in place
- Use host write_file(..., overwrite=True) or shell >| only after confirmation
"""


_INTERPRETERS = {"python", "python3", "perl", "ruby", "node", "sh", "bash", "zsh", "php"}
_NO_INTERPRETER_HINT = (
    "No script interpreter runs here, only the commands listed by help. "
    "To change a file: edit <path> --find <old> --replace <new>, sed -i 's/old/new/g' <path>, "
    "or cat <<'EOF' >| <path> to rewrite it. "
    "To work on text: grep, cut, sort, uniq -c, tr, sed, awk '{print $2, $1}'."
)
_CONTROL_WORDS = {"for", "while", "until", "if", "case", "function", "do", "done", "then", "else", "elif", "fi", "esac"}


def run_command_chain(db: Session, session, raw_cmd: str) -> VirtualCommandResult:
    pieces = split_chain(raw_cmd)
    refused = _control_flow_error(pieces)
    if refused:
        # Refused as a whole: run piece by piece, `do rm ...` would fail while what follows still ran.
        return VirtualCommandResult("", refused.render(), 2, {"parse_error": refused.as_artifact(), "results": []})
    return _run_pieces(db, session, pieces)


def _control_flow_error(pieces: list[dict[str, str]]):
    for item in pieces:
        cmd = item["cmd"]
        end = group_end(cmd, 0)
        if end is not None:
            inner = _control_flow_error(split_chain(_group_body(cmd, end)))
            if inner:
                return inner
            continue
        words = cmd.split(None, 1)
        if words and words[0] in _CONTROL_WORDS:
            return make_parse_error(
                "unsupported_control_flow",
                f"`{words[0]}` is shell control flow, which is not supported; nothing was run.",
                suggestion="For many files use a glob (rm /workspace/tmp/*.log, sed -i 's/a/b/' /workspace/src/*.py) "
                "or find <dir> -name <glob> -exec <command> {} \\; and send one command per step otherwise.",
            )
    return None


def _group_body(cmd: str, end: int) -> str:
    return cmd[1:end].strip().rstrip(";")


def _run_pieces(db: Session, session, pieces: list[dict[str, str]]) -> VirtualCommandResult:
    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []
    artifacts: dict[str, Any] = {"results": []}
    last_exit = 0
    last_stdout_exact = False

    for item in pieces:
        op = item["op"]
        cmd = item["cmd"]
        if (op == "&&" and last_exit != 0) or (op == "||" and last_exit == 0):
            continue
        end = group_end(cmd, 0)
        if end is not None:
            result = _run_group(db, session, cmd, end)
            inner = dict(result.artifacts or {})
            artifacts["results"].extend(inner.pop("results", []))
            result = VirtualCommandResult(result.stdout, result.stderr, result.exit_code, inner)
        else:
            result = run_single_command(db, session, cmd)
            artifacts["results"].append({"cmd": cmd, "exit_code": result.exit_code, "artifacts": result.artifacts})
        last_exit = result.exit_code
        if result.stdout:
            stdout_chunks.append(result.stdout)
            last_stdout_exact = bool(isinstance(result.artifacts, dict) and result.artifacts.get("no_trailing_newline"))
        if result.stderr:
            stderr_chunks.append(result.stderr)
        if isinstance(result.artifacts, dict):
            artifacts.update(result.artifacts)

    return VirtualCommandResult(
        stdout=_join_chain_stdout(stdout_chunks, last_exact=last_stdout_exact),
        stderr="\n".join(chunk for chunk in stderr_chunks if chunk).strip(),
        exit_code=last_exit,
        artifacts=artifacts,
    )


def _run_group(db: Session, session, cmd: str, end: int) -> VirtualCommandResult:
    """`( a; b )` or `{ a; b; }`, optionally followed by `| command` or a redirect.

    The commands run in turn, as one step of the chain. After `( ... )` the working directory
    is what it was before, as after a subshell; `{ ... }` keeps a `cd`.
    """
    from iruka_vfs.pathing.resolution import node_path as _node_path, resolve_path

    tail = cmd[end + 1 :].strip()
    discard_stderr = False
    if tail.endswith("2>/dev/null"):
        tail = tail[: -len("2>/dev/null")].strip()
        discard_stderr = True
    if tail and not (tail.startswith("|") or tail.startswith(">")):
        error = make_parse_error(
            "unsupported_after_group",
            f"unsupported text after the group: {tail}",
            suggestion="A group may be followed by `| command`, `> file`, `>> file`, `&&`, `||` or `;`.",
        )
        return VirtualCommandResult("", error.render(), 2, {"parse_error": error.as_artifact()})

    cwd_before = session.cwd_node_id
    result = _run_pieces(db, session, split_chain(_group_body(cmd, end)))
    if cmd.startswith("(") and session.cwd_node_id != cwd_before:
        # The group may have moved or removed the original directory.
        # A bare cd takes the caller home when there is nothing to restore.
        previous = resolve_path(db, session.workspace_id, cwd_before, ".")
        restore = ["cd", _node_path(db, previous)] if previous is not None else ["cd"]
        exec_argv(db, session, restore, input_text="")
    stderr = "" if discard_stderr else result.stderr
    if not tail:
        return VirtualCommandResult(result.stdout, stderr, result.exit_code, result.artifacts)

    text = result.stdout + ("\n" if result.stdout and not result.stdout.endswith("\n") else "")
    follow = tail[1:].strip() if tail.startswith("|") else f"cat {tail}"
    after = run_single_command(db, session, follow, stdin_text=text)
    artifacts = dict(result.artifacts or {})
    artifacts["results"] = list(artifacts.get("results", [])) + [
        {"cmd": follow, "exit_code": after.exit_code, "artifacts": after.artifacts}
    ]
    if isinstance(after.artifacts, dict):
        artifacts.update({key: value for key, value in after.artifacts.items() if key != "results"})
    return VirtualCommandResult(
        after.stdout, "\n".join(chunk for chunk in (stderr, after.stderr) if chunk), after.exit_code, artifacts
    )


def _exec_test(db: Session, session, name: str, args: list[str]) -> VirtualCommandResult:
    """`test -f path` / `[ -f path ]`: exit 0 or 1 and print nothing, for use before && and ||."""
    from iruka_vfs.cache.ops import get_node_content
    from iruka_vfs.pathing.resolution import resolve_path

    usage = "Supported: test [!] -e|-f|-d|-s <path>, test [!] -n|-z <text>, test <a> = <b>, test <a> != <b>; also written [ ... ]"
    words = [str(word) for word in args]
    if name == "[":
        if not words or words[-1] != "]":
            return VirtualCommandResult("", f"[: missing closing ]. {usage}", 2, {})
        words = words[:-1]
    negate = False
    while words and words[0] == "!":
        negate = not negate
        words = words[1:]
    if len(words) == 2 and words[0] in ("-e", "-f", "-d", "-s"):
        node = resolve_path(db, session.workspace_id, session.cwd_node_id, words[1])
        if words[0] == "-e":
            holds = node is not None
        elif words[0] == "-d":
            holds = node is not None and node.node_type == "dir"
        elif words[0] == "-f":
            holds = node is not None and node.node_type == "file"
        else:
            holds = node is not None and node.node_type == "file" and get_node_content(db, node) != ""
    elif len(words) == 2 and words[0] in ("-n", "-z"):
        holds = (words[1] != "") == (words[0] == "-n")
    elif len(words) == 3 and words[1] in ("=", "==", "!="):
        holds = (words[0] == words[2]) == (words[1] != "!=")
    elif len(words) == 1:
        holds = words[0] != ""
    else:
        return VirtualCommandResult("", f"{name}: unsupported test. {usage}", 2, {})
    return VirtualCommandResult("", "", 0 if holds != negate else 1, {"noop": True})


def _join_chain_stdout(chunks: list[str], *, last_exact: bool) -> str:
    """The stdout of a chain: each command's output on its own lines, the final newline dropped.

    The exception is a last command that passes text on as it is (`cat`, `head`, `tail`, `sed`,
    `tr`, `tee`, `printf`, `echo -n`): its end is kept, so a reader can tell whether the file
    ends with a newline. Without that, `cat log` looked as if the last line were unterminated
    and the next `printf '\\nline' >> log` left a blank line in the file.
    Leading spaces are kept: `cat -n` and `uniq -c` align their first line with them.
    """
    if not chunks:
        return ""
    if not last_exact:
        return "\n".join(chunk.rstrip("\n") for chunk in chunks).rstrip().lstrip("\n")
    earlier = "\n".join(chunk.rstrip("\n") for chunk in chunks[:-1]).lstrip("\n")
    return f"{earlier}\n{chunks[-1]}" if earlier else chunks[-1]


def run_single_command(db: Session, session, cmd: str, *, stdin_text: str = "") -> VirtualCommandResult:
    try:
        with search_time_budget():
            return _run_single_command(db, session, cmd, stdin_text=stdin_text)
    except WorkspaceLimitError as exc:
        return VirtualCommandResult("", str(exc), 1, {"limit_error": str(exc)})


def _run_single_command(db: Session, session, cmd: str, *, stdin_text: str = "") -> VirtualCommandResult:

    parsed, parse_error = parse_pipeline_and_redirect_detailed(cmd)
    if parse_error:
        return VirtualCommandResult("", parse_error.render(), 2, {"parse_error": parse_error.as_artifact()})

    pipeline = parsed.get("pipeline") or []
    redirect = parsed.get("redirect")
    merge_stderr = bool(parsed.get("merge_stderr"))
    discard_stderr = bool(parsed.get("discard_stderr"))
    ignore_error = bool(parsed.get("ignore_error"))
    or_fallback = list(parsed.get("or_fallback") or [])
    input_text = str(parsed.get("stdin_text") or "") or stdin_text
    pipeline_artifacts: list[dict[str, Any]] = []
    last_result = VirtualCommandResult("", "", 0, {})

    stdin_path = parsed.get("stdin_path")
    if stdin_path:
        from iruka_vfs.cache.ops import get_node_content as _get_node_content
        from iruka_vfs.integrations.agent.path_guidance import format_missing_path_error as _format_missing_path_error
        from iruka_vfs.pathing.resolution import resolve_path as _resolve_path

        source = _resolve_path(db, session.workspace_id, session.cwd_node_id, stdin_path)
        if not source or source.node_type != "file":
            message = _format_missing_path_error("<", stdin_path, db=db, session=session)
            return VirtualCommandResult("", message, 1, {})
        input_text = _get_node_content(db, source)

    from iruka_vfs.runtime.tree_commands import expand_globs

    for position, argv in enumerate(pipeline):
        argv = pipeline[position] = expand_globs(db, session, argv)
        last_result = exec_argv(db, session, argv, input_text=input_text)
        pipeline_artifacts.append({"argv": argv, "exit_code": last_result.exit_code, "artifacts": last_result.artifacts})
        if last_result.exit_code != 0 and merge_stderr and position < len(pipeline) - 1:
            # `cmd 2>&1 | next`: the error text is what the next command was asked to read.
            merged = "\n".join(chunk for chunk in (last_result.stdout, last_result.stderr) if chunk)
            input_text = merged + ("\n" if merged and not merged.endswith("\n") else "")
            continue
        if last_result.exit_code != 0 and not last_result.stderr and position < len(pipeline) - 1:
            # A status, not an error: `diff a b` found differences, `grep` matched nothing. The
            # rest of the pipe runs on what was printed and decides the exit code, as in a shell.
            # A command that failed with a message still stops the pipe, so the message is seen.
            input_text = _text_for_redirect([argv], last_result, last_result.stdout)
            continue
        if last_result.exit_code != 0:
            stdout = last_result.stdout
            stderr = last_result.stderr
            if discard_stderr:
                stderr = ""
            if merge_stderr and stderr:
                stdout = (stdout + ("\n" if stdout and not stdout.endswith("\n") else "") + stderr).strip()
                stderr = ""
            artifacts = {"pipeline": pipeline_artifacts}
            if isinstance(last_result.artifacts, dict):
                artifacts.update(last_result.artifacts)
            if ignore_error:
                artifacts["ignored_error"] = True
                artifacts["or_fallback"] = or_fallback
                return VirtualCommandResult(stdout=stdout, stderr="" if discard_stderr else stderr, exit_code=0, artifacts=artifacts)
            if or_fallback:
                fallback_result = exec_argv(db, session, or_fallback, input_text="")
                artifacts["or_fallback"] = or_fallback
                artifacts["fallback_exit_code"] = fallback_result.exit_code
                if isinstance(fallback_result.artifacts, dict):
                    artifacts["fallback_artifacts"] = fallback_result.artifacts
                combined_stdout = "\n".join(
                    chunk for chunk in [stdout, fallback_result.stdout] if chunk
                ).strip()
                combined_stderr = "\n".join(
                    chunk for chunk in [stderr, "" if discard_stderr else fallback_result.stderr] if chunk
                ).strip()
                return VirtualCommandResult(
                    stdout=combined_stdout,
                    stderr=combined_stderr,
                    exit_code=fallback_result.exit_code,
                    artifacts=artifacts,
                )
            return VirtualCommandResult(stdout=stdout, stderr=stderr, exit_code=last_result.exit_code, artifacts=artifacts)
        # The next command reads complete lines, as it would from a real pipe: without the
        # final newline `grep ... | wc -l` counted one line too few.
        input_text = _text_for_redirect([argv], last_result, last_result.stdout)

    effective_stdout = last_result.stdout
    effective_stderr = last_result.stderr
    if discard_stderr:
        effective_stderr = ""
    if merge_stderr and effective_stderr:
        effective_stdout = (effective_stdout + ("\n" if effective_stdout and not effective_stdout.endswith("\n") else "") + effective_stderr).strip()
        effective_stderr = ""

    if redirect and str(redirect.get("path") or "") == "/dev/null":
        redirect = None  # output thrown away, as asked
        effective_stdout = ""
    if redirect:
        write_result = apply_redirect(
            db,
            session,
            output_text=_text_for_redirect(pipeline, last_result, effective_stdout),
            redirect=redirect,
        )
        if write_result.exit_code != 0:
            artifacts = {"pipeline": pipeline_artifacts}
            if isinstance(write_result.artifacts, dict):
                artifacts.update(write_result.artifacts)
            return VirtualCommandResult("", write_result.stderr, write_result.exit_code, artifacts)
        return VirtualCommandResult("", "", 0, {"pipeline": pipeline_artifacts, "redirect": write_result.artifacts})

    artifacts = {"pipeline": pipeline_artifacts}
    if isinstance(last_result.artifacts, dict):
        artifacts.update(last_result.artifacts)
    return VirtualCommandResult(effective_stdout, effective_stderr, last_result.exit_code, artifacts)


def exec_argv(db: Session, session, argv: list[str], *, input_text: str = "") -> VirtualCommandResult:
    from iruka_vfs.mirror.mutation import mutate_workspace_mirror
    from iruka_vfs.pathing.resolution import node_path as _node_path, resolve_path
    from iruka_vfs.runtime.editing import exec_edit, exec_patch
    from iruka_vfs.runtime.filesystem import must_get_node
    from iruka_vfs.runtime.fs_commands import exec_basename, exec_cp, exec_dirname, exec_head, exec_mkdir, exec_mv, exec_rm, exec_sort, exec_tail, exec_touch, exec_wc
    from iruka_vfs.runtime.search import exec_find
    from iruka_vfs.tree_view import render_virtual_tree
    from iruka_vfs.runtime import text_commands

    if not argv:
        return VirtualCommandResult("", "", 0, {})

    name = argv[0]
    args = argv[1:]
    # "command" bypasses the two agent-friendly presets. Keep the dispatch
    # local and bounded even for a chain of repeated command prefixes.
    agent_defaults = name != "command"
    if not agent_defaults:
        if args and args[0] == "--":
            args = args[1:]
        if not args or args[0] not in {"ls", "grep"}:
            return VirtualCommandResult("", "command: supported forms are command ls and command grep", 2, {})
        name, args = args[0], args[1:]

    if name == "pwd":
        cwd = must_get_node(db, session.cwd_node_id, workspace_id=session.workspace_id)
        return VirtualCommandResult(_node_path(db, cwd), "", 0, {})

    if name == "cd":
        target = args[0] if args else "/workspace"
        node = resolve_path(db, session.workspace_id, session.cwd_node_id, target)
        if not node or node.node_type != "dir":
            return VirtualCommandResult("", f"cd: no such directory: {target}", 1, {})
        session.cwd_node_id = node.id
        changed = mutate_workspace_mirror(
            session.workspace_id,
            tenant_key=getattr(session, "tenant_id", None),
            mutate=lambda mirror: _mutate_cd(mirror, int(node.id)),
            metadata_only=True,
        )
        if changed is None:
            session.updated_at = utc_now()
            db.add(session)
            db.flush()
        return VirtualCommandResult("", "", 0, {"cwd": _node_path(db, node)})

    if name == "ls":
        from iruka_vfs.runtime.tree_commands import exec_ls

        return exec_ls(db, session, args, agent_defaults=agent_defaults)

    if name == "cat":
        return text_commands.exec_cat(db, session, args, input_text=input_text)

    if name == "find":
        return exec_find(db, session, args)

    if name in {"rg", "grep"}:
        from iruka_vfs.runtime.grep_command import exec_grep

        return exec_grep(db, session, name, args, input_text=input_text, agent_defaults=agent_defaults)

    if name == "xargs":
        if not args:
            return VirtualCommandResult("", "xargs: missing command", 1, {})
        placeholder = None
        null_delimited = False
        while args and str(args[0]).startswith("-"):
            flag = str(args[0])
            if flag in {"-r", "-0", "-t", "--no-run-if-empty"}:
                null_delimited |= flag == "-0"
                args = args[1:]
            elif flag == "-I" and len(args) > 1:
                placeholder, args = str(args[1]), args[2:]
            elif flag.startswith("-I") and len(flag) > 2:
                placeholder, args = flag[2:], args[1:]
            elif flag == "-n" and len(args) > 1 and str(args[1]) == "1" or flag == "-n1":
                placeholder, args = placeholder or "", args[(1 if flag == "-n1" else 2) :]
            else:
                return VirtualCommandResult("", f"xargs: unsupported option: {flag}. Supported: -I NAME, -n 1", 1, {})
        if not args:
            return VirtualCommandResult("", "xargs: missing command", 1, {})
        if null_delimited:
            # A path may itself contain spaces, quotes or line breaks.
            stdin_paths = input_text.removesuffix("\0").split("\0") if input_text else []
        else:
            stdin_paths = [line.strip() for line in input_text.splitlines() if line.strip()]
        if not stdin_paths:
            return VirtualCommandResult("", "", 0, {"input_count": 0})
        if placeholder is not None:
            # One run per input line; the first failure stops the rest and is reported.
            outputs: list[str] = []
            merged: dict[str, Any] = {"input_count": len(stdin_paths), "written_paths": [], "removed_paths": []}
            for done, item in enumerate(stdin_paths):
                argv = [str(arg).replace(placeholder, item) for arg in args] if placeholder else [*args, item]
                result = exec_argv(db, session, argv, input_text="")
                if result.stdout:
                    outputs.append(result.stdout)
                made = result.artifacts or {}
                merged["written_paths"].extend(made.get("written_paths") or ([made["target"]] if isinstance(made.get("target"), str) else []))
                merged["removed_paths"].extend(made.get("removed_paths") or [])
                if result.exit_code != 0:
                    note = f" (stopped after {done} of {len(stdin_paths)} inputs)"
                    return VirtualCommandResult("\n".join(outputs), result.stderr + note, result.exit_code, merged)
            return VirtualCommandResult("\n".join(outputs), "", 0, merged)
        result = exec_argv(db, session, args + stdin_paths, input_text="")
        artifacts = dict(result.artifacts or {})
        artifacts["input_count"] = len(stdin_paths)
        artifacts["expanded_argv"] = args + stdin_paths
        return VirtualCommandResult(result.stdout, result.stderr, result.exit_code, artifacts)

    if name == "wc":
        return exec_wc(db, session, args, input_text=input_text)
    if name == "mkdir":
        return exec_mkdir(db, session, args)
    if name == "cp":
        return exec_cp(db, session, args)
    if name == "mv":
        return exec_mv(db, session, args)
    if name == "rm":
        return exec_rm(db, session, args)
    if name == "head":
        return exec_head(db, session, args, input_text=input_text)
    if name == "tail":
        return exec_tail(db, session, args, input_text=input_text)
    if name == "sort":
        return exec_sort(db, session, args, input_text=input_text)
    if name == "sed":
        if len(args) == 3 and args[0] == "-n" and re.fullmatch(r"\d+,\d+p", str(args[1])):
            return _exec_sed_range(db, session, args)
        return text_commands.exec_sed(db, session, args, input_text=input_text)
    if name in _TEXT_COMMANDS:
        return getattr(text_commands, f"exec_{name}")(db, session, args, input_text=input_text)
    if name == "rmdir":
        from iruka_vfs.runtime.tree_commands import exec_rmdir

        return exec_rmdir(db, session, args)
    if name == "true":
        return VirtualCommandResult("", "", 0, {"noop": True})
    if name == "false":
        return VirtualCommandResult("", "", 1, {"noop": True})
    if name in ("test", "["):
        return _exec_test(db, session, name, args)
    if name == "status":
        return _exec_status(db, session)
    if name == "verify":
        return _exec_verify(db, session, args)
    if name == "basename":
        return exec_basename(args)
    if name == "dirname":
        return exec_dirname(args)
    if name == "edit":
        return exec_edit(db, session, args, input_text=input_text)
    if name == "patch":
        return exec_patch(db, session, args, input_text=input_text)
    if name == "tree":
        return VirtualCommandResult(render_virtual_tree(db, session.workspace_id), "", 0, {})
    if name == "echo":
        words = list(args)
        no_newline = escapes = False
        while words and re.fullmatch(r"-[neE]+", str(words[0])):
            no_newline = no_newline or "n" in words[0]
            escapes = (escapes or "e" in words[0]) and "E" not in words[0]
            words.pop(0)
        text = " ".join(words)
        if escapes:
            text = _printf_unescape(text)
        return VirtualCommandResult(text, "", 0, {"no_trailing_newline": True} if no_newline else {})
    if name == "printf":
        return _exec_printf(args)
    if name == ":":
        return VirtualCommandResult("", "", 0, {"noop": True})
    if name == "help":
        return VirtualCommandResult(
            HELP_TEXT,
            "",
            0,
            {
                "supported_commands": [
                    "pwd",
                    "cd",
                    "ls",
                    "cat",
                    "find",
                    "rg",
                    "grep",
                    "status",
                    "verify",
                    "wc",
                    "mkdir",
                    "touch",
                    "cp",
                    "mv",
                    "rm",
                    "head",
                    "tail",
                    "sort",
                    "sed",
                    "uniq",
                    "cut",
                    "tr",
                    "awk",
                    "diff",
                    "tee",
                    "nl",
                    "rmdir",
                    "basename",
                    "dirname",
                    "edit",
                    "patch",
                    "tree",
                    "xargs",
                    "echo",
                    "printf",
                    "true",
                    "false",
                    "test",
                    "help",
                ],
                "command_prefixes": ["command ls", "command grep"],
                "redirects": [">", ">|", ">>"],
                "heredoc": {"supported": True, "pattern": "cat <<'EOF' > /workspace/file ... EOF"},
                "compat_tails": ["2>/dev/null", "|| true", "|| :", "|| help"],
                "write_root": "/workspace",
            },
        )
    if name == "touch":
        return exec_touch(db, session, args)

    if name in _INTERPRETERS:
        return VirtualCommandResult("", f"unsupported command: {name}. {_NO_INTERPRETER_HINT}", 127, {})
    return VirtualCommandResult("", f"unsupported command: {name}. Try: help", 127, {})


_PRINTF_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", '"': '"', "'": "'", "a": "\a", "0": "\0"}
_PRINTF_SPEC = re.compile(r"%(?P<flags>[-0 +]*)(?P<width>\d+)?(?:\.(?P<precision>\d+))?(?P<kind>[a-zA-Z%])")


def _printf_unescape(text: str) -> str:
    return re.sub(r"\\(.)", lambda found: _PRINTF_ESCAPES.get(found.group(1), found.group(0)), text, flags=re.DOTALL)


def _exec_printf(args: list[str]) -> VirtualCommandResult:
    """`printf FORMAT [ARG...]`: %s %b %d %i %f and %%, with the format reused while arguments remain."""
    if args and args[0] == "--":
        args = args[1:]
    if not args:
        return VirtualCommandResult("", "printf: missing format. Example: printf '%s\\n' first second", 1, {})
    template, values = args[0], list(args[1:])
    specs = [found for found in _PRINTF_SPEC.finditer(template) if found.group("kind") != "%"]
    for found in specs:
        if found.group("kind") not in "sbdif":
            return VirtualCommandResult(
                "", f"printf: unsupported format: {found.group(0)}. Supported: %s %b %d %i %f %%", 1, {}
            )

    def render() -> str:
        def fill(found: re.Match[str]) -> str:
            kind = found.group("kind")
            if kind == "%":
                return "%"
            raw = values.pop(0) if values else ""
            layout = "%" + found.group("flags") + (found.group("width") or "")
            if found.group("precision") is not None:
                layout += "." + found.group("precision")
            if kind in "sb":
                return (layout + "s") % (_printf_unescape(raw) if kind == "b" else raw)
            try:
                if kind == "f":
                    return (layout + "f") % float(raw or 0)
                return (layout + "d") % int(raw or 0)
            except ValueError:
                raise ValueError(f"{raw}: not a number (for {found.group(0)})") from None

        pieces: list[str] = []
        position = 0
        for found in _PRINTF_SPEC.finditer(template):
            pieces.append(_printf_unescape(template[position : found.start()]))
            pieces.append(fill(found))
            position = found.end()
        pieces.append(_printf_unescape(template[position:]))
        return "".join(pieces)

    try:
        output = render()
        while values and specs:
            output += render()
    except ValueError as exc:
        return VirtualCommandResult("", f"printf: {exc}", 1, {})
    return VirtualCommandResult(output, "", 0, {"no_trailing_newline": True})


_TEXT_COMMANDS = {"nl", "uniq", "cut", "tr", "awk", "diff", "tee"}


def _exec_sed_range(db: Session, session, args: list[str]) -> VirtualCommandResult:
    from iruka_vfs.cache.ops import get_node_content
    from iruka_vfs.integrations.agent.path_guidance import format_missing_path_error
    from iruka_vfs.pathing.resolution import node_path as _node_path, resolve_path

    usage_error = "sed: unsupported usage; supported form: sed -n 'START,ENDp' FILE"
    expression_error = "sed: unsupported expression; supported form: sed -n 'START,ENDp' FILE"

    if len(args) != 3 or args[0] != "-n":
        return VirtualCommandResult("", usage_error, 1, {})

    expression, target = args[1], args[2]
    match = re.fullmatch(r"([0-9]+),([0-9]+)p", expression)
    if not match:
        return VirtualCommandResult("", expression_error, 1, {})

    start_line = int(match.group(1))
    end_line = int(match.group(2))
    if start_line < 1:
        return VirtualCommandResult("", "sed: line numbers must start at 1", 1, {})
    if end_line < start_line:
        return VirtualCommandResult("", "sed: end line must be greater than or equal to start line", 1, {})

    node = resolve_path(db, session.workspace_id, session.cwd_node_id, target)
    if not node or node.node_type != "file":
        return VirtualCommandResult("", format_missing_path_error("sed", target, db=db, session=session), 1, {})

    node_path = _node_path(db, node)
    lines = get_node_content(db, node).splitlines(keepends=True)
    selected = lines[start_line - 1 : end_line]
    return VirtualCommandResult(
        "".join(selected),
        "",
        0,
        {"path": node_path, "files": [node_path], "start": start_line, "end": end_line, "no_trailing_newline": True},
    )


def _mutate_cd(mirror, cwd_node_id: int):
    from iruka_vfs.mirror.context import active_agent, set_mirror_cwd_node_id

    changed = set_mirror_cwd_node_id(mirror, active_agent(), cwd_node_id)
    return changed, changed


def _format_ls_entry(node, *, long_format: bool, display_name: str | None = None) -> str:
    if display_name is None:
        display_name = f"{node.name}/" if node.node_type == "dir" else node.name
    if not long_format:
        return display_name
    type_label = "dir" if node.node_type == "dir" else "file"
    size_bytes = len((getattr(node, "content_text", "") or "").encode("utf-8")) if node.node_type == "file" else 0
    version_no = int(getattr(node, "version_no", 1) or 1)
    updated_at = _format_ls_timestamp(getattr(node, "updated_at", None))
    return f"{type_label:<4} size={size_bytes} version={version_no} mtime={updated_at} {display_name}"


def _format_ls_timestamp(value: datetime | None) -> str:
    if not isinstance(value, datetime):
        return "-"
    return value.strftime("%Y-%m-%dT%H:%M:%S")


def _format_ls_missing_target(db: Session, session, target: str) -> str:
    missing = _format_missing_target_hint("ls", target, db=db, session=session, directory_style=True)
    return missing.replace("ls: ", "ls: cannot access '", 1).replace(": No such file or directory.", "': No such file or directory.", 1)


def _format_ls_unsupported_option(flag: str) -> str:
    if flag == "-R":
        return "ls: unsupported option: -R. Try: tree for recursion or find /workspace -name <file>"
    return f"ls: unsupported option: {flag}"


def _format_search_unsupported_option(command: str, flag: str) -> str:
    supported = "-l, -c, -n, -i" if command == "rg" else "-l, -c, -v, -n, -i, -r"
    return (
        f"{command}: unsupported option: {flag}. Supported options: {supported}. "
        f"Try: {command} -l PATTERN /workspace to locate files or {command} -c PATTERN <paths> to count matches."
    )


def _expand_short_flags(flags: list[str]) -> list[str]:
    expanded: list[str] = []
    for flag in flags:
        if flag.startswith("-") and not flag.startswith("--") and len(flag) > 2:
            expanded.extend(f"-{part}" for part in flag[1:])
            continue
        expanded.append(flag)
    return expanded


def _format_count_outputs(counts: list[tuple[str, int]], *, single_target: bool) -> list[str]:
    if single_target and len(counts) == 1:
        return [str(counts[0][1])]
    return [f"{path}:{count}" for path, count in counts]


def _exec_status(db: Session, session) -> VirtualCommandResult:
    from iruka_vfs.mirror.context import active_workspace_mirror
    from iruka_vfs.integrations.agent.guidance import GUIDANCE_STATE_KEY, render_task_guidance_status, task_guidance_from_state

    mirror = active_workspace_mirror()
    state = {}
    if mirror is not None:
        state = dict((mirror.workspace_metadata or {}).get(GUIDANCE_STATE_KEY) or {})
    task_guidance = task_guidance_from_state(state)
    return VirtualCommandResult(
        render_task_guidance_status(task_guidance),
        "",
        0,
        {
            "task_guidance": task_guidance.task_guidance,
            "verification_hint": task_guidance.verification_hint,
            "modified_paths": task_guidance.modified_paths,
            "state_source": "workspace_metadata",
        },
    )


def _exec_verify(db: Session, session, args: list[str]) -> VirtualCommandResult:
    from iruka_vfs.mirror.context import active_workspace_mirror
    from iruka_vfs.integrations.agent.guidance import GUIDANCE_STATE_KEY, task_guidance_from_state

    targets = list(args)
    if not targets:
        mirror = active_workspace_mirror()
        state = {}
        if mirror is not None:
            state = dict((mirror.workspace_metadata or {}).get(GUIDANCE_STATE_KEY) or {})
        guidance = task_guidance_from_state(state)
        targets = list(guidance.task_guidance["verification"]["pending_verification_paths"])
    if not targets:
        return VirtualCommandResult("No pending verification paths.", "", 0, {"files": [], "verification": "noop"})
    return exec_argv(db, session, ["cat", *targets], input_text="")


def _format_missing_target_hint(command: str, target: str, *, db: Session, session, directory_style: bool) -> str:
    from iruka_vfs.integrations.agent.path_guidance import format_missing_path_error

    return format_missing_path_error(command, target, directory_style=directory_style, db=db, session=session)


def _text_for_redirect(pipeline: list[list[str]], last_result: VirtualCommandResult, output_text: str) -> str:
    """What a redirect writes: the command's output as a shell would have produced it.

    Commands that print lines return them without the final newline (results are shown that way).
    Written to a file as they are, two `echo line >> file` would run the lines together.
    `cat` (and a heredoc, which runs as `cat`) passes content through unchanged, and
    `echo -n` asks for no newline.
    """
    if output_text.endswith("\n"):
        return output_text
    command = pipeline[-1][0] if pipeline and pipeline[-1] else ""
    if (last_result.artifacts or {}).get("no_trailing_newline"):
        return output_text  # cat, tr, sed, printf, echo -n: the text is passed on as it is
    if not output_text and command != "echo":
        return output_text  # nothing was printed; a bare `echo` prints an empty line
    return output_text + "\n"


def apply_redirect(db: Session, session, *, output_text: str, redirect: dict[str, str]) -> VirtualCommandResult:
    from iruka_vfs.cache.ops import get_node_content
    from iruka_vfs.pathing.resolution import node_path as _node_path, resolve_parent_for_create, resolve_path
    from iruka_vfs.runtime.filesystem import get_or_create_child_file, write_file as _write_file
    from iruka_vfs.service_ops.file_api import allow_write_path, detect_ambiguous_create_target, format_ambiguous_create_target_message, resolve_target_path_for_write
    from iruka_vfs.write_conflicts import build_overwrite_conflict, format_overwrite_conflict_message

    target_path = redirect["path"]
    op = redirect["op"]
    force = bool(redirect.get("force"))
    node = resolve_path(db, session.workspace_id, session.cwd_node_id, target_path)
    if node and node.node_type == "dir":
        return VirtualCommandResult("", f"redirect: {target_path}: is a directory", 1, {})

    resolved_target = resolve_target_path_for_write(db, session, target_path, node=node)
    if not resolved_target:
        return VirtualCommandResult("", f"redirect: cannot create {target_path}: invalid parent path", 1, {})
    allowed, deny_reason = allow_write_path(db, session, resolved_target)
    if not allowed:
        return VirtualCommandResult("", f"redirect: {deny_reason}", 1, {"path": resolved_target})
    conflict = detect_ambiguous_create_target(db, session, target_path, node=node)
    if conflict is not None:
        return VirtualCommandResult(
            "",
            format_ambiguous_create_target_message(conflict, source="redirect"),
            1,
            conflict,
        )

    if not node:
        parent, name = resolve_parent_for_create(db, session.workspace_id, session.cwd_node_id, target_path)
        if not parent:
            return VirtualCommandResult("", f"redirect: cannot create {target_path}: invalid parent path", 1, {})
        node = get_or_create_child_file(db, session.workspace_id, parent.id, name, "")
    elif op == ">" and not force:
        conflict = build_overwrite_conflict(_node_path(db, node), source="redirect")
        conflict["op"] = op
        return VirtualCommandResult(
            "",
            format_overwrite_conflict_message(_node_path(db, node), source="redirect"),
            1,
            conflict,
        )

    new_content = output_text
    if op == ">>":
        new_content = get_node_content(db, node) + output_text

    version_no = _write_file(db, node, new_content, op="redirect_append" if op == ">>" else "redirect_write")
    return VirtualCommandResult("", "", 0, {"path": _node_path(db, node), "op": op, "version": version_no})
