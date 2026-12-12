"""Shared read-only check options for direct, panel and MCP requests."""


def add_case_options(parser):
    parser.add_argument("--cases", action="store_true", help="配合 --task 展开参数样例，不接值")
    parser.add_argument("--case-value", help="配合 --task 精确查找静态参数输入，例如 --case-value=100!0.0")


def case_error(task, cases, case_value):
    if (cases or case_value is not None) and not task:
        return "--cases 和 --case-value 需要配合 --task"
    if case_value is not None and (len(case_value) > 1024 or "\0" in case_value):
        return "--case-value 最多 1024 个字符，不能包含 NUL"


def check_flags(task=None, *, cases=False, case_value=None, graph_only=False, limit=None):
    flags = []
    if task is not None:
        flags.append(f"--task={task}")
    if cases:
        flags.append("--cases")
    if case_value is not None:
        flags.append(f"--case-value={case_value}")
    if graph_only:
        flags.append("--graph-only")
    if limit is not None:
        flags.append(f"--limit={limit}")
    return flags


def brief_command(command, target, *, panel=True, prefix=(), local=False, **options):
    """Leave space for trailing flags. Protect option-like filenames."""
    flags = ["--brief", *check_flags(**options)]
    if panel and local:
        flags.append("--local")
    if target.startswith("-"):
        flags.append("--")
    if panel:
        return [*prefix, "panel", "ask", *flags, command, target]
    return [*prefix, command, *flags, target]
