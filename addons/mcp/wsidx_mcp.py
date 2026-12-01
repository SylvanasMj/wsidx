"""Optional read-only MCP access to an indexed wsidx workspace."""

import argparse
import asyncio
from contextlib import asynccontextmanager, suppress
from importlib import import_module
import json
import subprocess
import sys
from pathlib import Path
from typing import Annotated, Literal


def build_server(root: Path, query_cache=None):
    from mcp import types
    from mcp.server.mcpserver import Context, MCPServer
    from pydantic import PositiveInt, StringConstraints

    from wsidx_core.cli import main as wsidx_main
    from wsidx_core.query_cache import QueryCache, SAMPLE_SECONDS
    from wsidx_core.report import collect_records
    from wsidx_core.sqlite_store import cache_index_reads
    from wsidx_core.workflow import literal_locations, locate, supplement

    # Load the adapter for panel tools before the first request. The workflow
    # library itself stays independent of command implementations.
    import_module("wsidx_core.commands.panel")

    cache = query_cache if query_cache is not None else QueryCache("off")
    read_cache = None if cache.mode == "off" else cache

    @asynccontextmanager
    async def lifespan(_server):
        async def monitor():
            while True:
                await asyncio.sleep(SAMPLE_SECONDS)
                cache.refresh_budget()

        cache.refresh_budget()
        task = asyncio.create_task(monitor()) if read_cache is not None else None
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    text = Annotated[str, StringConstraints(min_length=1)]
    read_only = types.ToolAnnotations(readOnlyHint=True, openWorldHint=False)
    server = MCPServer(
        "wsidx", lifespan=lifespan,
        instructions=(
            "Read an indexed workspace through its panel hierarchy. Use workspace_overview "
            "to discover panels. For references use a panel-qualified path when available. "
            "Use format='brief' for routine file and reference locations. Inspect partial, truncated, "
            "freshness and cross_panel before drawing conclusions. Brief references include an item number. "
            "Use the route's target and generation_id to expand that item and optionally one occurrence. "
            "Use workspace_workflow for live paths, indexed basenames or literal matches. Keep include='none' for "
            "location-only requests. Use 'references' or 'impact' for supplemental locations. For one known first-hop "
            "branch, pass its panel-relative path as via with include='impact'. When a caller needs "
            "the first result early and the client does not display MCP progress, start the location-only and "
            "supplemental calls in one parallel batch for an already selected file. Use Git and the project's own "
            "test runner to verify changes. Expand only the requested original evidence."
        ),
    )

    def run_panel(*args: str):
        with cache_index_reads(read_cache), collect_records() as records:
            try:
                code = wsidx_main([f"--root={root}", "panel", *args])
            except SystemExit:
                code = 2
                records.append({"rec": "error", "cmd": "panel", "exit_code": code,
                                "message": "Invalid panel query arguments."})
        return code, records

    def respond(payload) -> types.CallToolResult:
        result = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=result)], isError=payload["exit_code"] != 0,
        )

    def query(*args: str) -> types.CallToolResult:
        code, records = run_panel(*args)
        return respond({"exit_code": code, "records": records})

    @server.tool(annotations=read_only)
    def query_cache_status() -> types.CallToolResult:
        """Show the SQLite query cache budget, retained bytes, and hits for this MCP server."""
        return respond({"exit_code": 0, "cache": cache.status()})

    @server.tool(annotations=read_only)
    def workspace_overview(panel: text | None = None, limit: PositiveInt = 10) -> types.CallToolResult:
        """List panels, or show one panel's directories, entries, project files and tests. Use "." for the root."""
        if panel is None:
            return query("list")
        return query("ask", "context", f"--to={panel}", f"--limit={limit}")

    @server.tool(annotations=read_only)
    def find_file(
        path: text, panel: text | None = None, limit: PositiveInt = 10,
        format: Literal["compact", "brief"] = "compact",
    ) -> types.CallToolResult:
        """Find an exact basename or path. Use brief for paths and essential status. Bare names search all panels."""
        args = ["ask", "--exact", f"--{format}", f"--limit={limit}"]
        if panel is not None:
            args.append(f"--to={panel}")
        elif not any(character in path for character in "/\\:"):
            args.append("--all")
        return query(*args, "--", "search", path)

    @server.tool(annotations=read_only)
    def find_references(
        target: text, limit: PositiveInt = 10, format: Literal["compact", "brief"] = "compact",
    ) -> types.CallToolResult:
        """Find incoming references to a workspace path or panel:path. Use brief for locations with expansion item numbers."""
        return query("ask", f"--{format}", f"--limit={limit}", "--", "refs", target)

    @server.tool(annotations=read_only)
    def expand_evidence(
        target: text, generation: text, view: Literal["refs", "cross", "audit"] = "refs",
        limit: PositiveInt = 50, item: PositiveInt | None = None, occurrence: PositiveInt | None = None,
    ) -> types.CallToolResult:
        """Expand a view at the returned generation. For refs, select an item and optionally one occurrence (both 1-based)."""
        args = ["expand", f"--generation={generation}", f"--limit={limit}"]
        if item is not None:
            args.append(f"--item={item}")
        if occurrence is not None:
            args.append(f"--occurrence={occurrence}")
        return query(*args, "--", view, target)

    @server.tool(annotations=read_only)
    async def workspace_workflow(
        ctx: Context, query: text | None = None, search: Literal["path", "literal"] = "path",
        include: Literal["none", "references", "impact"] = "none", limit: PositiveInt = 10,
        path: text | None = None, via: text | None = None,
    ) -> types.CallToolResult:
        """Locate a file with query or path, or locate literal text with query. For two-hop impact, via selects one first-hop path."""
        errors = (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired)
        try:
            if path is not None and (search != "path" or (query is not None and query != path)):
                raise ValueError("path 是路径查询的别名。query 与 path 同时传入时值须一致")
            query = query if query is not None else path
            if query is None:
                raise ValueError("请传入 query 或 path")
            if via is not None and include != "impact":
                raise ValueError("via 适用于两层影响查询")
            if search == "literal":
                if include != "none":
                    raise ValueError("引用或影响查询需要先选定文件")
                first = await asyncio.to_thread(literal_locations, root, query, limit)
            else:
                first = await asyncio.to_thread(locate, root, query, limit, run_panel)
        except errors as exc:
            return respond({"exit_code": 2, "message": str(exc)[:300]})

        payload = {"exit_code": 0, "primary": first}
        if include == "none":
            return respond(payload)
        if first["total"] != 1:
            payload["supplement"] = {"state": "needs-selection" if first["total"] else "not-found"}
            return respond(payload)

        [hit] = first["locations"]
        await ctx.report_progress(1, 2, f"已定位 {hit['path']}，正在核对相关位置")
        try:
            with cache_index_reads(read_cache):
                later = await asyncio.to_thread(supplement, root, hit["target"], include, limit, run_panel, via=via)
        except errors as exc:
            later = {"state": "unavailable", "message": str(exc)[:300]}
        payload["supplement"] = later
        return respond(payload)

    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path, help="workspace directory")
    parser.add_argument("--query-cache", default="off", metavar="off|auto|16|32|64|128",
                        help="extra SQLite query cache ceiling in MiB, or auto")
    args = parser.parse_args()
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from wsidx_core.filesystem_paths import workspace_path
    from wsidx_core.query_cache import MODES, QueryCache

    root = Path(workspace_path(args.root)).resolve()
    if not root.is_dir():
        parser.error(f"Workspace directory is unavailable: {args.root}")

    if args.query_cache not in MODES:
        parser.error("--query-cache must be off, auto, 16, 32, 64, or 128")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    try:
        server = build_server(root, QueryCache(args.query_cache))
    except ModuleNotFoundError as exc:
        if exc.name != "mcp":
            raise
        parser.error("Install the MCP add-on's requirements.txt in this Python environment.")
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
