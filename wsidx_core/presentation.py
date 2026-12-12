"""Opt-in presentation preferences. No discovery of processes, user files or session history."""

import json
import os


def choose(client=None):
    """Return a view for this request only. The host owns the identity and mapping."""
    mode = os.environ.get("WSIDX_ADAPT", "guided")
    if mode in ("guided", "evidence"):
        return mode
    if mode != "auto":
        return None
    if client is None:
        model = os.environ.get("WSIDX_MODEL")
        effort = os.environ.get("WSIDX_REASONING_EFFORT")
    elif isinstance(client, dict):
        model, effort = client.get("model"), client.get("effort")
    else:
        return None
    if not all(isinstance(v, str) and 0 < len(v) <= 128 for v in (model, effort)):
        return None
    raw = os.environ.get("WSIDX_PROFILES", "")
    if not raw or len(raw) > 16384:
        return None
    try:
        rules = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    by_effort = rules.get(model) if isinstance(rules, dict) else None
    value = by_effort.get(effort) if isinstance(by_effort, dict) else None
    return value if value in ("guided", "evidence") else None


def introduction(style):
    if style == "guided":
        return ("跨目录找实现与测试，先用 panel ask search <关键词> --content --all --brief，"
                "再照 next_check 查函数。已有断言行号可用 line <路径> <行号> 查所属类和导入。"
                "单独 find 默认只查当前面板的路径与摘要。")
    return ("已知源码路径可用 panel ask check <路径> --task <函数名> --brief --cases，"
            "直接看候选的参数化样例。只知道关键词先用 panel ask search <关键词> --content --all --brief。")


def advise(style, summary):
    """Change a proposed next step, never the scope or evidence of the current request."""
    if not style:
        return
    if summary.get("next_check"):
        if style == "evidence":
            argv = summary["next_check"]
            argv.insert(argv.index("--brief") + 1, "--cases")
        else:
            summary["next_step"] = "照 next_check 选测，参数样例加 --cases。已有行号用 line <工作区路径> <行号> 查归属和导入。"
    elif style == "guided" and summary.get("hint") and "--all" in summary["hint"]:
        summary["next_step"] = "需要源码或测试时，先照 hint 扩大搜索范围，再判断有没有命中。"
