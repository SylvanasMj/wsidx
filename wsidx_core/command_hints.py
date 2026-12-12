"""Repair a few recognizable read-only CLI shapes. Never dispatch a suggestion."""

from contextlib import redirect_stderr
from io import StringIO
import json
import sys


def _repair(words):
    """A single local change only. Do not guess roots, file names or a search scope."""
    if words[:1] == ["ask"]:
        return ["panel", *words], "ask 是 panel 的子命令。"
    ask = words[:2] == ["panel", "ask"]
    if words[0] == "panel":
        body = words[2:] if ask else words[1:]
        if body[:1] == ["--brief"]:
            body = body[1:]
        if body[:1] == ["line"]:
            return body, "line 是顶层命令，路径可带面板名。"
        if body[:1] == ["read"] and len(body) >= 2 and body[1].endswith((".py", ".pyi")):
            words = body
    if words[0] in ("read", "line"):
        args = words[1:-1] if words[-1] == "--brief" else words[1:]
        if len(args) == 3 and all(x.isdecimal() for x in args[1:]) and args[0].endswith((".py", ".pyi")):
            return ["line", *args[:2], "--end-line", args[2], *words[4:]], "Python 行范围用顶层 line 和 --end-line。"
    if words[:1] == ["line"]:
        if len(words) == 2:
            path, _, number = words[1].rpartition(":")
            if path.endswith((".py", ".pyi")) and number.isdecimal():
                return ["line", path, number], "请将文件路径和行号分开。"
    if (ask or words[0] == "check") and words.count("--cases") == 1 and "check" in words:
        pos = words.index("--cases")
        if pos + 1 < len(words) and not words[pos + 1].startswith("-"):
            value = words[pos + 1]
            if all(not x.startswith("--case-value") for x in words):
                return [*words[:pos], f"--case-value={value}", *words[pos + 2:]], (
                    "--cases 不接值。若要精确查输入，可改用 --case-value。")


def explain_error(argv, build_parser):
    """Preserve argparse's exit status and stdout. Emit argv as data, never shell text."""
    words = list(argv)
    while words and words[0].split("=", 1)[0] in ("--root", "--disable-module"):
        del words[:1 if "=" in words[0] else 2]
    if not words or any(x in ("-h", "--h", "--he", "--hel", "--help")
                        or x.startswith(("--run", "--junit")) for x in words):
        return
    fix = _repair(words)
    if not fix:
        return
    candidate, reason = fix
    # Validate with the actual command grammar; never execute an input or a candidate.
    try:
        with redirect_stderr(StringIO()):
            parsed = build_parser(include_panel=True, include_tune=False,
                                  include_project=False).parse_args(candidate)
    except SystemExit:
        return
    from wsidx_core.check_arguments import case_error

    if parsed.cmd == "panel" and parsed.panel_action == "ask":
        if not parsed.query or (parsed.cases or parsed.case_value is not None) and (
                parsed.command != "check" or not parsed.task):
            return
        if parsed.task is not None and (parsed.command != "check" or not parsed.task.strip()):
            return
        if parsed.limit is not None and parsed.limit <= 0:
            return
    elif parsed.cmd == "check":
        if not parsed.task or parsed.run is not None or parsed.case_value is None:
            return
    elif parsed.cmd == "line":
        if parsed.line < 1 or (parsed.end_line is not None and parsed.end_line < parsed.line):
            return
    else:
        return
    if parsed.cmd != "line" and case_error(parsed.task, parsed.cases, parsed.case_value):
        return
    prefix = argv[:len(argv) - len(words)]
    print(json.dumps({"suggestion": [*prefix, *candidate], "reason": reason,
                      "executed": False}, ensure_ascii=False), file=sys.stderr)
