"""Optional, stateless client preferences. No access to source files or tool execution."""

import json
import os


_STYLES = ("guided", "evidence", "coach", "verify")


def resolve(client):
    if client is None:
        model = os.environ.get("WSIDX_MODEL")
        effort = os.environ.get("WSIDX_REASONING_EFFORT")
    elif isinstance(client, dict):
        if "preference" in client:
            value = client["preference"]
            return value if value in _STYLES else None
        model = client.get("model")
        effort = client.get("effort", client.get("reasoning_effort"))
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
    return value if value in _STYLES else None


def guidance(style, *, mcp=False):
    if style == "coach":
        if mcp:
            return "直接把 next_check 对象传给 workspace_workflow。查输入用 case_value，cases 只接受布尔值。"
        return "照抄 next_check 参数，保留 panel ask。查输入加 --case-value=值，--cases 不接值。已知行号直接用顶层 line 路径 行号。"
    if style == "verify":
        lookup = "search='line' 加 path 和 line" if mcp else "顶层 line 路径 行号"
        return f"按 next_check 选测。用{lookup}核对断言，区分调用方与传入参数。"


def path_guidance():
    return "刚查的是正文中的路径文字。若已知文件和行号，用顶层 line <工作区路径> <行号>，无需 panel ask。"


def review_step(path, line, *, mcp=False):
    """A follow-up suggestion only. It never adds text from a second source read."""
    if mcp:
        return {"search": "line", "path": path, "line": line}
    return ["line", path, str(line)]
