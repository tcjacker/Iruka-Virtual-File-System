"""The text commands of the virtual shell: cat, nl, wc, sort, uniq, cut, tr, sed, awk, diff, tee.

Each reads its files (or the piped input), hands the text to ``text_tools`` and shapes the
result. Commands that print lines return them without the final newline; a redirect or a pipe
adds it (``_text_for_redirect`` in ``executor.py``). ``cat``, ``tr``, ``sed`` and ``tee`` pass
text through as it is, so they mark their result ``no_trailing_newline``: nothing is added and,
as the last command of a line, nothing is taken away either, so the result shows whether the
text ends with a newline.
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from iruka_vfs.models import VirtualCommandResult
from iruka_vfs.runtime import text_tools
from iruka_vfs.runtime.awk import AWK_HELP, run_awk
from iruka_vfs.runtime.text_tools import ToolUsageError


def _fail(name: str, message: str) -> VirtualCommandResult:
    return VirtualCommandResult("", f"{name}: {message}", 1, {})


def _read_inputs(db: Session, session, name: str, targets: list[str], input_text: str):
    """The text of each target, in order (``-`` or no target: the piped input)."""
    from iruka_vfs.cache.ops import get_node_content
    from iruka_vfs.integrations.agent.path_guidance import format_missing_path_error
    from iruka_vfs.pathing.resolution import node_path as _node_path, resolve_path

    if not targets:
        return [input_text], [], None
    texts: list[str] = []
    files: list[str] = []
    for target in targets:
        if target == "-":
            texts.append(input_text)
            continue
        node = resolve_path(db, session.workspace_id, session.cwd_node_id, target)
        if node is not None and node.node_type == "dir":
            return [], [], _fail(name, f"{target}: is a directory")
        if not node:
            return [], [], VirtualCommandResult("", format_missing_path_error(name, target, db=db, session=session), 1, {})
        texts.append(get_node_content(db, node))
        files.append(_node_path(db, node))
    return texts, files, None


def _split_flags(args: list[str], *, valued: str = "", known: str) -> tuple[dict[str, str | bool], list[str], str | None]:
    """Short options, clustered or not; ``valued`` ones take the rest of the word or the next one."""
    options: dict[str, str | bool] = {}
    rest: list[str] = []
    index = 0
    while index < len(args):
        arg = str(args[index])
        if arg == "--":
            rest.extend(str(item) for item in args[index + 1 :])
            break
        if not arg.startswith("-") or arg == "-":
            rest.append(arg)
            index += 1
            continue
        position = 1
        while position < len(arg):
            flag = arg[position]
            if flag in valued:
                value = arg[position + 1 :]
                if not value:
                    if index + 1 >= len(args):
                        return {}, [], f"option -{flag} needs a value"
                    index += 1
                    value = str(args[index])
                options[flag] = value
                break
            if flag not in known:
                return {}, [], f"unsupported option: -{flag}"
            options[flag] = True
            position += 1
        index += 1
    return options, rest, None


def _lines_of(texts: list[str]) -> list[str]:
    lines: list[str] = []
    for text in texts:
        lines.extend(text.splitlines())
    return lines


def _source(files: list[str]) -> dict:
    return {"files": files} if files else {"source": "stdin"}


def exec_cat(db: Session, session, args: list[str], *, input_text: str) -> VirtualCommandResult:
    options, targets, error = _split_flags(args, known="nAbE")
    if error:
        return _fail("cat", f"{error}. Supported: -n (number lines), -b (number non-blank lines), -A (show line ends as $)")
    texts, files, failure = _read_inputs(db, session, "cat", targets, input_text)
    if failure:
        return failure
    text = "".join(texts)  # concatenation: nothing is added between two files
    artifacts = {"files": files} if files else {}
    if options.get("A") or options.get("E"):
        return VirtualCommandResult(text_tools.show_line_ends(text), "", 0, {**artifacts, "no_trailing_newline": True})
    if options.get("n") or options.get("b"):
        numbered = text_tools.number_lines(text.splitlines(), skip_blank=bool(options.get("b")))
        return VirtualCommandResult("\n".join(numbered), "", 0, artifacts)
    return VirtualCommandResult(text, "", 0, {**artifacts, "no_trailing_newline": True})


def exec_nl(db: Session, session, args: list[str], *, input_text: str) -> VirtualCommandResult:
    options, targets, error = _split_flags(args, valued="bw", known="")
    if error or options.get("b", "t") not in ("a", "t"):
        return _fail("nl", "supported: nl [-ba] [file]  (-ba numbers blank lines too)")
    texts, files, failure = _read_inputs(db, session, "nl", targets, input_text)
    if failure:
        return failure
    numbered = text_tools.number_lines(_lines_of(texts), skip_blank=options.get("b", "t") != "a")
    return VirtualCommandResult("\n".join(numbered), "", 0, _source(files))


def exec_wc(db: Session, session, args: list[str], *, input_text: str) -> VirtualCommandResult:
    options, targets, error = _split_flags(args, known="lwcm")
    if error:
        return _fail("wc", f"{error}. Supported: -l lines, -w words, -c bytes, -m characters")
    columns = [name for flag, name in (("l", "lines"), ("w", "words"), ("c", "bytes"), ("m", "chars")) if options.get(flag)]
    if not columns:
        columns = ["lines", "words", "bytes"]
    texts, files, failure = _read_inputs(db, session, "wc", targets, input_text)
    if failure:
        return failure
    if not targets:
        counts = text_tools.count_text(input_text)
        return VirtualCommandResult(" ".join(str(counts[name]) for name in columns), "", 0, {"source": "stdin"})
    rows: list[str] = []
    totals = {name: 0 for name in columns}
    for target, text in zip(targets, texts):
        counts = text_tools.count_text(text)
        for name in columns:
            totals[name] += counts[name]
        label = files[len(rows)] if target != "-" and len(rows) < len(files) else target
        rows.append(" ".join(str(counts[name]) for name in columns) + f" {label}")
    if len(targets) > 1:
        rows.append(" ".join(str(totals[name]) for name in columns) + " total")
    return VirtualCommandResult("\n".join(rows), "", 0, {"files": files, "total": totals[columns[0]]})


def exec_sort(db: Session, session, args: list[str], *, input_text: str) -> VirtualCommandResult:
    options, targets, error = _split_flags(args, valued="kt", known="rnuf")
    if error:
        return _fail("sort", f"{error}. Supported: -r reverse, -n numeric, -u unique, -f ignore case, -k N, -t SEP")
    key_field = None
    if options.get("k"):
        digits = str(options["k"]).split(",")[0].rstrip("nr")
        if not digits.isdigit() or int(digits) < 1:
            return _fail("sort", f"invalid key: -k {options['k']}. Example: sort -t, -k2 FILE")
        key_field = int(digits)
    texts, files, failure = _read_inputs(db, session, "sort", targets, input_text)
    if failure:
        return failure
    ordered = text_tools.sort_lines(
        _lines_of(texts),
        reverse=bool(options.get("r")) or str(options.get("k", "")).endswith("r"),
        numeric=bool(options.get("n")) or "n" in str(options.get("k", ""))[1:],
        unique=bool(options.get("u")),
        ignore_case=bool(options.get("f")),
        key_field=key_field,
        separator=str(options["t"]) if options.get("t") else None,
    )
    return VirtualCommandResult("\n".join(ordered), "", 0, _source(files))


def exec_uniq(db: Session, session, args: list[str], *, input_text: str) -> VirtualCommandResult:
    options, targets, error = _split_flags(args, known="cdui")
    if error or len(targets) > 1:
        return _fail("uniq", f"{error or 'one input file at most'}. Supported: -c count, -d repeated only, -u unrepeated only, -i ignore case")
    texts, files, failure = _read_inputs(db, session, "uniq", targets, input_text)
    if failure:
        return failure
    lines = text_tools.uniq_lines(
        _lines_of(texts),
        count=bool(options.get("c")),
        repeated=bool(options.get("d")),
        unique=bool(options.get("u")),
        ignore_case=bool(options.get("i")),
    )
    return VirtualCommandResult("\n".join(lines), "", 0, _source(files))


def exec_cut(db: Session, session, args: list[str], *, input_text: str) -> VirtualCommandResult:
    options, targets, error = _split_flags(args, valued="dfc", known="s")
    if error:
        return _fail("cut", f"{error}. Supported: -d DELIM -f LIST, -c LIST, -s")
    texts, files, failure = _read_inputs(db, session, "cut", targets, input_text)
    if failure:
        return failure
    try:
        lines = text_tools.cut_lines(
            _lines_of(texts),
            delimiter=str(options["d"]) if "d" in options else None,
            fields=str(options["f"]) if "f" in options else None,
            chars=str(options["c"]) if "c" in options else None,
            only_delimited=bool(options.get("s")),
        )
    except ToolUsageError as exc:
        return _fail("cut", str(exc))
    return VirtualCommandResult("\n".join(lines), "", 0, _source(files))


def exec_tr(db: Session, session, args: list[str], *, input_text: str) -> VirtualCommandResult:
    options, sets, error = _split_flags(args, known="ds")
    if error or not 1 <= len(sets) <= 2:
        return _fail("tr", f"{error or 'give one or two sets'}. Examples: tr a-z A-Z, tr -d '\\r', tr -s ' ', tr ',' '\\n'. It reads piped input or `< file`.")
    try:
        text = text_tools.tr_text(
            input_text, sets[0], sets[1] if len(sets) > 1 else None, delete=bool(options.get("d")), squeeze=bool(options.get("s"))
        )
    except ToolUsageError as exc:
        return _fail("tr", str(exc))
    return VirtualCommandResult(text, "", 0, {"source": "stdin", "no_trailing_newline": True})


def exec_awk(db: Session, session, args: list[str], *, input_text: str) -> VirtualCommandResult:
    words = [str(arg) for arg in args]
    separator: str | None = None
    variables: dict[str, str] = {}
    index = 0
    while index < len(words) and words[index].startswith("-") and words[index] != "-":
        word = words[index]
        index += 1
        if word == "--":
            break
        if word[1] not in "Fv":
            return _fail("awk", f"unsupported option: {word}. {AWK_HELP}")
        value = word[2:]
        if not value:
            if index >= len(words):
                return _fail("awk", f"option {word} needs a value. {AWK_HELP}")
            value = words[index]
            index += 1
        if word[1] == "F":
            separator = value
            continue
        name, equals, content = value.partition("=")
        if not equals or not name.isidentifier():
            return _fail("awk", f"-v needs name=value, not {value!r}")
        variables[name] = content
    if index >= len(words):
        return _fail("awk", f"missing program. {AWK_HELP}")
    targets = words[index + 1 :]
    texts, files, failure = _read_inputs(db, session, "awk", targets, input_text)
    if failure:
        return failure
    try:
        result = run_awk(words[index], list(zip(targets or [""], texts, strict=True)), separator=separator, variables=variables)
    except ToolUsageError as exc:
        return _fail("awk", str(exc))
    artifacts = _source(files)
    if result.text and not result.text.endswith("\n"):  # printf without a newline at the end
        return VirtualCommandResult(result.text, "", result.exit_code, {**artifacts, "no_trailing_newline": True})
    return VirtualCommandResult(result.text[:-1], "", result.exit_code, artifacts)


def exec_diff(db: Session, session, args: list[str], *, input_text: str) -> VirtualCommandResult:
    options, targets, error = _split_flags(args, valued="U", known="uq")
    if error or len(targets) != 2:
        return _fail("diff", f"{error or 'give two files'}. Supported: diff [-u] [-U N] [-q] FILE1 FILE2")
    texts, files, failure = _read_inputs(db, session, "diff", targets, input_text)
    if failure:
        return failure
    if texts[0] == texts[1]:
        return VirtualCommandResult("", "", 0, {"files": files, "identical": True})
    if options.get("q"):
        output = f"Files {targets[0]} and {targets[1]} differ"
    elif not options.get("u") and "U" not in options:
        output = text_tools.normal_diff(texts[0], texts[1])
    else:
        context = int(str(options["U"])) if str(options.get("U", "")).isdigit() else 3
        output = text_tools.unified_diff(texts[0], texts[1], before_name=targets[0], after_name=targets[1], context=context)
    # Exit code 1 means "the files differ", as with diff itself; stderr stays empty.
    return VirtualCommandResult(output, "", 1, {"files": files, "identical": False})


def exec_tee(db: Session, session, args: list[str], *, input_text: str) -> VirtualCommandResult:
    from iruka_vfs.runtime.executor import apply_redirect

    options, targets, error = _split_flags(args, known="a")
    if error or not targets:
        return _fail("tee", f"{error or 'missing file'}. Supported: tee [-a] FILE...")
    written: list[str] = []
    for target in targets:
        # The same rules as a redirect: `tee FILE` does not replace an existing file.
        result = apply_redirect(
            db, session, output_text=input_text, redirect={"op": ">>" if options.get("a") else ">", "path": target, "force": False}
        )
        if result.exit_code != 0:
            return VirtualCommandResult("", result.stderr.replace("redirect:", "tee:", 1), result.exit_code, result.artifacts)
        written.append(str((result.artifacts or {}).get("path") or target))
    return VirtualCommandResult(
        input_text, "", 0, {"written_paths": written, "path": written[0], "no_trailing_newline": True}
    )


def exec_sed(db: Session, session, args: list[str], *, input_text: str) -> VirtualCommandResult:
    from iruka_vfs.cache.ops import get_node_content
    from iruka_vfs.integrations.agent.path_guidance import format_missing_path_error
    from iruka_vfs.pathing.resolution import node_path as _node_path, resolve_path
    from iruka_vfs.runtime.filesystem import write_file
    from iruka_vfs.service_ops.file_api import allow_write_path

    quiet = in_place = extended = False
    scripts: list[str] = []
    positional: list[str] = []
    index = 0
    while index < len(args):
        arg = str(args[index])
        if arg in ("-n", "--quiet", "--silent"):
            quiet = True
        elif arg in ("-E", "-r", "--regexp-extended"):
            extended = True
        elif arg in ("-i", "--in-place"):
            in_place = True
            # BSD sed takes a backup suffix as the next word; `-i ''` means none.
            if index + 1 < len(args) and str(args[index + 1]) == "":
                index += 1
        elif arg.startswith("-i") and len(arg) > 2 and not arg[2:].strip("nEr"):
            in_place = True
            quiet = quiet or "n" in arg[2:]
            extended = extended or "E" in arg[2:] or "r" in arg[2:]
        elif arg in ("-ne", "-nE", "-En", "-nr", "-rn"):
            quiet = True
            extended = extended or "E" in arg or "r" in arg
            if "e" in arg:
                index += 1
                scripts.append(str(args[index]) if index < len(args) else "")
        elif arg in ("-e", "--expression"):
            index += 1
            if index >= len(args):
                return _fail("sed", "option -e needs an expression")
            scripts.append(str(args[index]))
        elif arg.startswith("-") and len(arg) > 1:
            return _fail("sed", f"unsupported option: {arg}. {text_tools._SED_HELP}")
        else:
            positional.append(arg)
        index += 1
    if not scripts:
        if not positional:
            return _fail("sed", f"missing expression. {text_tools._SED_HELP}")
        scripts.append(positional.pop(0))
    try:
        ops = text_tools.parse_sed(scripts, extended=extended)
    except ToolUsageError as exc:
        return _fail("sed", str(exc))

    if not in_place:
        texts, files, failure = _read_inputs(db, session, "sed", positional, input_text)
        if failure:
            return failure
        try:
            output = text_tools.apply_sed("".join(texts), ops, quiet=quiet)
        except ToolUsageError as exc:
            return _fail("sed", str(exc))
        return VirtualCommandResult(output, "", 0, {**_source(files), "no_trailing_newline": True})

    if not positional:
        return _fail("sed", "-i needs a file to edit")
    edits: list[tuple[object, str, str]] = []
    for target in positional:
        node = resolve_path(db, session.workspace_id, session.cwd_node_id, target)
        if not node or node.node_type != "file":
            return VirtualCommandResult("", format_missing_path_error("sed", target, db=db, session=session), 1, {})
        node_path = _node_path(db, node)
        allowed, deny_reason = allow_write_path(db, session, node_path)
        if not allowed:
            return VirtualCommandResult("", f"sed: {deny_reason}", 1, {"path": node_path})
        edits.append((node, node_path, text_tools.apply_sed(get_node_content(db, node), ops, quiet=quiet)))
    changed: list[str] = []
    unchanged: list[str] = []
    for node, node_path, after in edits:
        if after == get_node_content(db, node):
            unchanged.append(node_path)
            continue
        write_file(db, node, after, op="sed")
        changed.append(node_path)
    report = [f"edited {path}" for path in changed] + [f"no change in {path} (nothing matched)" for path in unchanged]
    artifacts: dict = {"written_paths": changed, "unchanged_paths": unchanged}
    if changed:
        artifacts["path"] = changed[0]
    return VirtualCommandResult("\n".join(report), "", 0, artifacts)
