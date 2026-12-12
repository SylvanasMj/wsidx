"""Opt-in presentation preferences. No discovery of processes, user files or session history."""

from functools import lru_cache
import os


@lru_cache(maxsize=1)
def _profiles():
    # Load only the shipped extension, never an "addons" package from the inspected project.
    from importlib.util import module_from_spec, spec_from_file_location
    from pathlib import Path

    file = Path(__file__).resolve().parents[1] / "addons/client_profiles/profile.py"
    if not file.is_file():
        return None
    spec = spec_from_file_location("_wsidx_client_profiles", file)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def choose(client=None):
    """Resolve anew for each request. Only the extension code is cached."""
    mode = os.environ.get("WSIDX_ADAPT", "guided")
    if mode in ("guided", "evidence"):
        return mode
    if mode not in ("auto", "coach", "verify"):
        return None
    profiles = _profiles()
    if profiles is None:
        return "guided"
    return profiles.resolve(client) if mode == "auto" else mode


def introduction(style):
    if style != "evidence":
        return ("跨目录找实现与测试，先用 panel ask search <关键词> --content --all --brief，"
                "再照 next_check 查函数。已有断言行号可用 line <路径> <行号> 查所属类和导入。"
                "单独 find 默认只查当前面板的路径与摘要。")
    return ("已知源码路径可用 panel ask check <路径> --task <函数名> --brief --cases，"
            "直接看候选的参数化样例。只知道关键词先用 panel ask search <关键词> --content --all --brief。")


def next_step(style, *, mcp=False):
    if style in ("coach", "verify"):
        return _profiles().guidance(style, mcp=mcp)
    if style == "guided":
        if mcp:
            return "按 next_check 选测，已知输入用 case_value。用 search='line' 加 path 和 line 查归属和导入。"
        return "照 next_check 选测，--cases 看样例，--case-value=值 查输入。已知行号用顶层 line <路径> <行号>。"


def review(style, groups, *, mcp=False, prefix=()):
    if style != "verify":
        return
    for group in groups:
        for test in group.get("task_tests", ()):
            path = group.get("workspace_paths", {}).get(test["path"], test["path"])
            if path.startswith("-"):
                path = "./" + path
            # A later assertion may use the first assertion's expected value as input.
            matches = test.get("case_lookup", {}).get("matches")
            line = matches[0]["assertion_line"] if matches else test["line"]
            step = _profiles().review_step(path, line, mcp=mcp)
            test["review_line"] = step if mcp else [*prefix, *step]


def advise(style, summary, query=""):
    """Change a proposed next step, never the scope or evidence of the current request."""
    if not style:
        return
    if summary.get("next_check"):
        if style == "evidence":
            argv = summary["next_check"]
            argv.insert(argv.index("--brief") + 1, "--cases")
        else:
            summary["next_step"] = next_step(style)
    elif style != "evidence" and summary.get("hint") and "--all" in summary["hint"]:
        summary["next_step"] = "需要源码或测试时，先照 hint 扩大搜索范围，再判断有没有命中。"
    if style == "coach" and query.lower().endswith((".py", ".pyi")):
        summary["next_step"] = _profiles().path_guidance()
