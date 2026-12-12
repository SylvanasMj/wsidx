"""Repair a few recognizable read-only CLI shapes. Never dispatch a suggestion."""

from contextlib import redirect_stderr, redirect_stdout
from copy import copy
from io import StringIO
import json
import os
import sys

from wsidx_core.filesystem_paths import display_path


def _repair(words):
    """Do not guess roots, file names or a search scope."""
    if words[:1] == ["ask"]:
        return ["panel", *words], "请用 panel ask。"
    ask = words[:2] == ["panel", "ask"]
    panel = words[0] == "panel"
    body = words
    if panel:
        body = words[2:] if ask else words[1:]
        if body[:1] == ["--brief"]:
            body = body[1:]
            body.insert(body.index("--") if "--" in body else len(body), "--brief")
    if body and body[0] in ("read", "line"):
        args = body[1:-1] if body[-1] == "--brief" else body[1:]
        if len(args) == 3 and all(x.isdecimal() for x in args[1:]) and args[0].endswith((".py", ".pyi")):
            return ["line", *args[:2], "--end-line", args[2], *body[4:]], "Python 行范围用顶层 line 和 --end-line。"
        if body[0] == "line" and len(args) == 1:
            path, _, number = args[0].rpartition(":")
            if path.endswith((".py", ".pyi")) and number.isdecimal():
                return ["line", path, number, *body[2:]], "请将文件路径和行号分开。"
        if panel and body[0] == "line":
            return body, "line 是顶层命令，路径可带面板名。"
    if (ask or words[0] == "check") and words.count("--cases") == 1 and "check" in words:
        pos = words.index("--cases")
        if pos + 1 < len(words) and not words[pos + 1].startswith("-"):
            value = words[pos + 1]
            # argparse accepts --case-v and other unambiguous abbreviations.
            if not any(x.startswith("--case-") for x in words):
                return [*words[:pos], f"--case-value={value}", *words[pos + 2:]], (
                    "--cases 不接值。若要精确查输入，可改用 --case-value。")


def _ask_conflict(parser, words):
    """Explain a rejected ask without copying argparse's localized error or user values."""
    for dest, command in (("cmd", "panel"), ("panel_action", "ask")):
        parser = next((a.choices.get(command) for a in parser._actions if a.dest == dest), None)
        if parser is None:
            return
    # Only the diagnostic copy may parse conflicting flags. Let argparse handle
    # abbreviations, repeated options, attached values and the -- separator.
    probe = copy(parser)
    probe._mutually_exclusive_groups = []
    parsed = probe.parse_args(words[1:])
    for group in parser._mutually_exclusive_groups:
        flags = [a.option_strings[0] for a in group._group_actions if getattr(parsed, a.dest) != a.default]
        if len(flags) > 1:
            return "、".join(flags) + " 只能选一项。"


def _valid(parser, candidate, words):
    """Check the same static constraints as dispatch. Never inspect a workspace."""
    try:
        parsed = parser.parse_args(candidate)
    except SystemExit:
        if words[0] == "ask" and (conflict := _ask_conflict(parser, words)):
            raise ValueError(conflict) from None
        raise
    if parsed.cmd == "line":
        from wsidx_core.panels import panel_id, query_path

        name, sep, path = parsed.path.rpartition(":")
        if sep:
            panel_id(name)
        return (query_path(path).lower().endswith((".py", ".pyi")) and parsed.line > 0
                and (parsed.end_line is None or parsed.end_line >= parsed.line))
    if parsed.cmd == "check":
        from wsidx_core.cli import _validate_check_options

        if parsed.run is not None or parsed.junit_report is not None:
            return False
        _validate_check_options(parser, parsed)
    elif parsed.cmd == "panel" and parsed.panel_action == "ask":
        from wsidx_core.commands.panel import _ask_options, _route_query

        _ask_options(parsed)
        _route_query(parsed)
    else:
        return False
    if "--cases" in words and "--cases" not in candidate:
        # If the target wasn't already present, the proposed value might be the target itself.
        before = parser.parse_args(words[:words.index("--cases")])
        if before.cmd == "panel":
            return before.command == "check" and before.query == parsed.query
        if before.paths == parsed.paths:
            raise ValueError("若要检查多个文件，请在 check 后连续写出所有路径，再写 --task 和 --cases。")
        return False
    return True


def explain_error(argv, build_parser):
    """Preserve argparse's exit status and stdout. Emit argv as data, never shell text."""
    words = list(argv)
    prefix = []
    while words and words[0].split("=", 1)[0] in ("--root", "--disable-module"):
        key, sep, value = words.pop(0).partition("=")
        if not sep:
            if not words or words[0].startswith("-"):
                return
            value = words.pop(0)
        if key == "--root":
            value = display_path(os.path.abspath(value))
        prefix.extend([key, value])
    if not words or any(x in ("-h", "--h", "--he", "--hel", "--help")
                        or x.startswith(("--run", "--junit")) for x in words):
        return
    fix = _repair(words)
    if not fix:
        return
    candidate, reason = fix
    candidate = [*prefix, *candidate]
    try:
        with redirect_stderr(StringIO()), redirect_stdout(StringIO()):
            parser = build_parser(include_panel=True, include_tune=False, include_project=False)
            if not _valid(parser, candidate, words):
                return
    except SystemExit:
        return
    except ValueError as exc:
        if words[0] in ("ask", "check"):
            # Path validation may append the raw input after a full-width colon.
            detail = reason + str(exc).partition("：")[0]
            print(json.dumps({"reason": detail, "executed": False}, ensure_ascii=False), file=sys.stderr)
        return
    print(json.dumps({"suggestion": candidate, "reason": reason,
                      "executed": False}, ensure_ascii=False), file=sys.stderr)
