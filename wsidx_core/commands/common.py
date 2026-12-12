"""Shared command helpers."""

import json
import sys

from wsidx_core.report import emit, note


def direct_scope_ready(args, meta):
    """Direct refs/check can replay an old hint long after a panel was moved."""
    if getattr(args, "_pinned_index", None) is not None:
        return True  # Already checked by ready_panel, including historical views.
    from wsidx_core.filesystem_paths import display_path
    from wsidx_core.panel_access import scope_state
    from wsidx_core.panels import PanelConfigError, panel_boundaries

    try:
        state = scope_state(meta.root, meta, panel_boundaries(meta.root))
    except PanelConfigError as exc:
        state, message, action = "unreadable-registry", str(exc), "list"
    else:
        if state == "ready":
            return True
        message, action = "索引与当前面板范围或 Python 包路径不一致，未查询关系。请维护后重试。", "maintain"
    emit({"rec": "error", "cmd": args.cmd, "ok": False, "exit_code": 2,
          "state": state, "message": message,
          "hint": ["--root", display_path(meta.root), "panel", action]})
    return False


def read_stdin_paths(args):
    """★ 管道式串联：`... | wsidx refs -` ⇒ 从 stdin 的 JSONL 里抽 path ✓"""
    if not args.paths or args.paths == ["-"]:
        if sys.stdin is None or sys.stdin.isatty():
            return []
        got = []
        for ln in sys.stdin:
            # ★ 2026-09-27 修根因：Windows PowerShell 把上游输出喂给原生进程时，
            #   会在**首行**写入 BOM(\ufeff)。而 Python 的 str.strip() 不把 \ufeff 当空白 ✗✓
            #   ⇒ json.loads 抛异常 ⇒ 掉进「裸文本」兜底 ⇒ 把整条 meta 口径行当成一个路径 ✗✓
            #   实测后果：`find X | refs -` 的第一条查询变成一串 JSON，命中 0（假阴性 ✓）
            ln = ln.strip().lstrip("\ufeff").strip()
            if not ln:
                continue
            parsed = None
            try:
                parsed = json.loads(ln)
            except Exception:
                parsed = None
            if isinstance(parsed, dict):
                for field in ("path", "to"):
                    path = parsed.get(field)
                    if isinstance(path, str) and path.strip():
                        got.append(path)
                        break
                # 其余 dict（口径行）一律跳过 —— ★ 口径行不是数据行 ✓
                continue
            # ★ 二次防线：解析失败但明显是 JSON 的行，也不许当路径用 ✗
            if ln[0] in "{[":
                note("★ 跳过一条无法解析的 JSON 行（不当路径用）：%s" % ln[:80])
                continue
            got.append(ln.strip('"\''))
        return got
    return args.paths


# ══════════════════════════════════════════════════════════════════════
# co-change —— 从 git 历史挖「哪些文件总是一起改」
# ══════════════════════════════════════════════════════════════════════
