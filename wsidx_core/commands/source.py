"""Explicit live Python source reads for both the CLI and the optional MCP adapter."""

from pathlib import Path

from wsidx_core.filesystem_paths import long_path
from wsidx_core.report import emit
from wsidx_core.workflow import source_location
from wsidx_core.workspace_scan import is_directory_link


_MAX_SOURCE_BYTES = 1024 * 1024


def inspect_line(root, path, line, end_line=None):
    from wsidx_core.source_context import describe

    try:
        if line < 1 or (end_line is not None and end_line < line):
            raise ValueError("行号从 1 开始，末行不能早于起始行")
        root = Path(long_path(root))
        location = source_location(root, path)
        if not location:
            panel, sep, suffix = path.partition(":")
            if sep and suffix.endswith((".py", ".pyi")) and "/" in suffix:
                alternate = source_location(root, suffix)
                if alternate and alternate["target"].partition(":")[0] == panel and alternate["target"] != path:
                    request = {"search": "line", "path": alternate["target"], "line": line}
                    if end_line is not None:
                        request["end_line"] = end_line
                    return 2, {"state": "unavailable", "executed": False, "suggestion": request,
                               "message": "目录与面板前缀重复。确认目标后可按建议重查。"}
            raise ValueError("文件不存在或不在可读范围内。请用工作区相对路径或 panel:path")
        source = root / location["path"]
        if (source.suffix.lower() not in (".py", ".pyi") or source.is_symlink()
                or any(is_directory_link(root / p) for p in Path(location["path"]).parents if p != Path("."))):
            raise ValueError("仅支持直接指定 Python 源文件")
        with source.open("rb") as stream:
            data = stream.read(_MAX_SOURCE_BYTES + 1)
        if len(data) > _MAX_SOURCE_BYTES:
            raise ValueError("文件超过行归属查询的 1 MiB 读取上限")
        result = describe(data, location["path"], line, end_line=end_line)
    except (ValueError, OSError, RuntimeError) as exc:
        return 2, {"state": "unavailable", "message": str(exc)[:300]}
    code = 0 if result["state"] == "ok" else 2
    return code, {"basis": "current-file", **location, **result}


def cmd_line(args):
    code, result = inspect_line(args.root, args.path, args.line, args.end_line)
    if fix := result.get("suggestion"):
        cmd = [*args._cli_prefix, "line"]
        if args.end_line is not None:
            cmd.extend(["--end-line", str(args.end_line)])
        if args.brief:
            cmd.append("--brief")
        if fix["path"].startswith("-"):
            cmd.append("--")
        cmd.extend([fix["path"], str(fix["line"])])
        result["suggestion"] = cmd
    if args.brief:
        for definition in result.get("owner", {}).values():
            definition.pop("start_line", None)
            definition.pop("end_line", None)
    emit({"rec": "meta" if not code else "error", "cmd": "line", "exit_code": code, **result})
    return code
