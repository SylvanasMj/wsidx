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


def _brief_cross(target, generation, records, limit):
    header = records[0]
    sources = header["related_panels"]
    directories = {panel["panel"]: panel["path"] for panel in sources}
    locations = []
    for entry in records[1:]:
        if entry.get("section") != "cross-candidate":
            continue
        row = entry["record"]
        panel = entry["panel"]
        path = (Path(directories[panel]) / row["from"]).as_posix()
        locations.append({"target": f"{panel}:{row['from']}", "path": path, "line": row.get("line"),
                          "match": row["match"], "verification_state": row["verification_state"]})
    return {"target": target, "generation": generation, "partial": header["partial"],
            "sources": [{**{key: panel[key] for key in ("panel", "generation_id", "freshness", "state") if key in panel},
                         **{key: panel[key] for key in ("external_anchors_capped", "truncated") if panel.get(key)},
                         **({"baseline_integrity": panel["baseline_integrity"]}
                            if panel.get("baseline_integrity") != "complete" else {})} for panel in sources],
            "locations": locations[:limit],
            "truncated": len(locations) > limit or any(panel.get("truncated") for panel in sources)}


def _request_style(ctx):
    """Only caller-supplied preferences. Never use a previous tool call's identity."""
    from wsidx_core.presentation import choose

    meta = getattr(ctx.request_context, "meta", None)
    fields = meta if isinstance(meta, dict) else getattr(meta, "model_extra", None)
    if fields and "wsidx.dev/client" in fields:
        return choose(fields["wsidx.dev/client"] or {})
    return choose()


def _test_actions(panels, *, task, cases, case_value, limit):
    """Return actions for the bound service. A terminal may be in another project."""
    options = {"search": "tests", "task": task, "limit": limit}
    if cases:
        options["cases"] = True
    if case_value is not None:
        options["case_value"] = case_value
    for panel in panels:
        if plan := panel.get("cross_from_first_hops"):
            plan.pop("command", None)
            plan.pop("check_commands", None)
            plan["tool"] = "expand_evidence"
            plan["arguments"] = {"target": plan["targets"][0], "generation": plan["generation"],
                                 "view": "cross", "format": "brief", "limit": limit}
            plan["next_checks"] = [dict(options, path=target) for target in plan["targets"][:3]]
        for item in panel.get("targets", ()):
            if hint := item.get("panel_hint"):
                hint.pop("command", None)
                hint["next_check"] = dict(options, path=hint["target"])
        if "range_hint" in panel:
            panel["range_hint"] = "按 next_line 查看当前原文。已知输入可用 case_value 精确查找。"
            for hit in panel["task_tests"]:
                path = panel.get("workspace_paths", {}).get(hit["path"], hit["path"])
                for block in hit.get("parameterization", ()):
                    if "next_line" in block:
                        block["next_line"] = {"search": "line", "path": path,
                                              "line": block["start_line"], "end_line": block["end_line"]}


def build_server(root: Path, query_cache=None):
    from mcp import types
    from mcp.server.mcpserver import Context, MCPServer
    from pydantic import PositiveInt, StringConstraints

    from wsidx_core.cli import build_parser, main as wsidx_main
    from wsidx_core.check_arguments import case_error, check_flags
    from wsidx_core.panel_views import brief_reply
    from wsidx_core.query_cache import QueryCache, SAMPLE_SECONDS
    from wsidx_core.panels import is_basename_query
    from wsidx_core.presentation import next_step, review
    from wsidx_core.report import collect_records
    from wsidx_core.sqlite_store import cache_index_reads
    from wsidx_core.workflow import literal_locations, locate, supplement

    # Load the adapter for panel tools before the first request. The workflow
    # library itself stays independent of command implementations.
    import_module("wsidx_core.commands.panel")
    # The server serves panel queries only. Each parse creates a fresh Namespace.
    panel_parser = build_parser(include_tune=False, include_project=False)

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
            "For locations, use find_file or find_references with format='brief'. "
            "Use panel:path for a known target; workspace_overview() lists panels. "
            "When you need one indexed snippet, call expand_evidence with target=route.target, "
            "generation=route.generation_id, item=reference.item from the same brief, and occurrence=1 "
            "for the first occurrence. Check partial, truncated, freshness and cross_panel before "
            "interpreting empty results. workspace_workflow can search literal text or trace impact. "
            "For literal results, follow next_search to expand the page when offered. "
            "next_check follows a test candidate, and next_check_basis shows which files were on the page. "
            "Follow supplied arguments for an impact branch. For tests use search='tests', "
            "query=source path, task=symbol. Use case_value for an exact input or cases=true for examples. "
            "Use search='line', query=Python file path and line=number for current source ownership. "
            "Cross-panel matches are candidates."
        ),
    )

    def run_panel(*args: str):
        with cache_index_reads(read_cache), collect_records() as records:
            try:
                # Apply per-request identity only at the MCP boundary.
                code = wsidx_main([f"--root={root}", "panel", *args], parser=panel_parser,
                                  client={}, cli_actions=False)
            except SystemExit:
                code = 2
                records.append({"rec": "error", "cmd": "panel", "exit_code": code,
                                "message": "Invalid panel query arguments."})
        if records:
            records[0].pop("expand_from_stdin", None)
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
    def workspace_overview(panel: text | None = None, limit: PositiveInt = 10,
                           format: Literal["brief", "full"] = "brief") -> types.CallToolResult:
        """List panels or see a panel's entries, tests and config. Use "." for root, full for all sections."""
        if panel is None:
            return query("list")
        code, records = run_panel("ask", "context", f"--to={panel}", f"--limit={limit}", f"--{format}")
        if format == "full":
            for row in records:
                record = row.get("record", {})
                if "next_queries" in record:
                    target = f"{row['panel']}:<panel-relative path>"
                    record["next_queries"] = {
                        "reference_lookup": {"tool": "find_references",
                                             "arguments": {"target": target, "format": "brief"}},
                        "before_or_after_edit": {"tool": "workspace_workflow",
                                                 "arguments": {"search": "tests", "path": target, "task": "<symbol>"}},
                    }
        return respond({"exit_code": code, "records": records})

    @server.tool(annotations=read_only)
    def find_file(
        path: text, panel: text | None = None, limit: PositiveInt = 10,
        format: Literal["compact", "brief"] = "compact",
    ) -> types.CallToolResult:
        """Find an exact basename or path. Use format='brief' for paths and essential status. Bare names search all panels."""
        args = ["ask", "--exact", f"--{format}", f"--limit={limit}"]
        if panel is not None:
            args.append(f"--to={panel}")
        elif is_basename_query(path):
            args.append("--all")
        return query(*args, "--", "search", path)

    @server.tool(annotations=read_only)
    def find_references(
        target: text, limit: PositiveInt = 10, format: Literal["compact", "brief"] = "compact",
    ) -> types.CallToolResult:
        """Find direct incoming references. Use format='brief' for paths, lines and item numbers. Keep the route's target and generation_id to expand an item."""
        return query("ask", f"--{format}", f"--limit={limit}", "--", "refs", target)

    @server.tool(annotations=read_only)
    def expand_evidence(
        target: text, generation: text, view: Literal["refs", "cross", "audit"] = "refs",
        limit: PositiveInt = 50, item: PositiveInt | None = None, occurrence: PositiveInt | None = None,
        format: Literal["full", "brief"] = "full",
    ) -> types.CallToolResult:
        """For one indexed snippet, use the brief route's target, generation_id as generation, and 1-based item and occurrence. Brief refs or cross list locations."""
        if format == "brief" and view == "audit":
            return respond({"exit_code": 2, "message": "brief 适用于 refs 或 cross"})
        args = ["expand", f"--generation={generation}", f"--limit={limit}"]
        if item is not None:
            args.append(f"--item={item}")
        if occurrence is not None:
            args.append(f"--occurrence={occurrence}")
        code, records = run_panel(*args, "--", view, target)
        if format == "brief" and code == 0 and view == "cross":
            return respond({"exit_code": code, **_brief_cross(target, generation, records, limit)})
        if format == "brief" and code == 0 and view == "refs" and item is None:
            records = [brief_reply("refs", records[0]["routes"], records[1:], "not-queried")]
        return respond({"exit_code": code, "records": records})

    @server.tool(annotations=read_only)
    async def workspace_workflow(
        ctx: Context, query: text | None = None, search: Literal["path", "literal", "tests", "line"] = "path",
        include: Literal["none", "references", "impact"] = "none", limit: PositiveInt = 10,
        path: text | None = None, via: text | None = None, task: text | None = None, cases: bool = False,
        line: PositiveInt | None = None, end_line: PositiveInt | None = None, case_value: str | None = None,
    ) -> types.CallToolResult:
        """Use search='line', path, line and optional end_line. Continue with next_request. For tests use search='tests', path, task=symbol and case_value for an exact input or cases=true for examples. Follow cross_from_first_hops.next_checks on this service. For impact, via selects a panel-relative first hop. Follow first_hop.follow_up or cross_from_first_hops. Use import_hint with the same generation."""
        errors = (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired)
        try:
            if path is not None and (search == "literal" or (query is not None and query != path)):
                raise ValueError("path 是路径查询的别名。query 与 path 同时传入时值须一致")
            query = query if query is not None else path
            if query is None:
                raise ValueError("请传入 query 或 path")
            if via is not None and include != "impact":
                raise ValueError("via 适用于两层影响查询")
            if case_value is not None and search != "tests":
                raise ValueError("case_value 仅适用于 search='tests'")
            if search == "line":
                if line is None or include != "none" or task is not None or cases:
                    raise ValueError("行查询需要文件路径和 line，可选 end_line，不可同时请求选测、引用或影响")
                from wsidx_core.commands.source import inspect_line

                code, info = await asyncio.to_thread(inspect_line, root, query, line, end_line)
                if "next_line" in info:
                    info["next_request"] = {"search": "line", "path": info["path"],
                                            "line": info["next_line"], "end_line": info["end_line"]}
                return respond({"exit_code": code, **info})
            if line is not None or end_line is not None:
                raise ValueError("line 和 end_line 仅适用于 search='line'")
            if search == "tests":
                if include != "none" or not task or not task.strip():
                    raise ValueError("选测需要 task 关键词，不能同时请求引用或影响")
                if error := case_error(task, cases, case_value):
                    raise ValueError(error)
                flags = check_flags(task, cases=cases, case_value=case_value, limit=limit)
                code, records = await asyncio.to_thread(
                    run_panel, "ask", "--brief", *flags, "--", "check", query)
                result = {"exit_code": code, "records": records}
                if records:
                    panels = records[0].get("routes", []) + records[0].get("related_panels", [])
                    review(_request_style(ctx), panels, mcp=True)
                    _test_actions(panels, task=task, cases=cases, case_value=case_value, limit=limit)
                    hints = [p.pop("case_hint", None) for p in panels]
                    if code == 0 and any(hints):
                        result["next_cases"] = {"search": "tests", "query": query, "task": task,
                                                "cases": True, "limit": limit}
                return respond(result)
            if task is not None or cases:
                raise ValueError("task 和 cases 仅适用于 search='tests'")
            if search == "literal":
                if include != "none":
                    raise ValueError("引用或影响查询需要先选定文件")
                first = await asyncio.to_thread(literal_locations, root, query, limit, check_hint=True)
            else:
                first = await asyncio.to_thread(locate, root, query, limit, run_panel)
        except errors as exc:
            return respond({"exit_code": 2, "message": str(exc)[:300]})

        payload = {"exit_code": 0, "primary": first}
        if search == "literal":
            first["search_scope"] = {"mode": "workspace-tree", "root": ".", "basis": first["basis"]}
            hint = first.pop("check_hint", None)
            if hint:
                style = _request_style(ctx)
                target = hint.get("source", hint["test"])["target"]
                next_test = {"search": "tests", "query": target, "task": query, "limit": limit}
                if style == "evidence":
                    next_test["cases"] = True
                elif step := next_step(style, mcp=True):
                    payload["next_step"] = step
                payload["next_check"] = next_test
                payload["next_check_basis"] = hint
            if first["truncated"]:
                if limit < 100:
                    payload["next_search"] = {"search": "literal", "query": query, "limit": min(100, limit * 3)}
                else:
                    payload["next_search_hint"] = "自动扩查已到上限。请用更具体的字面查询缩小范围。"
        if include == "none":
            return respond(payload)
        if first["total"] != 1:
            payload["supplement"] = {"state": "needs-selection" if first["total"] else "not-found"}
            return respond(payload)
        if first.get("new_paths") == "not-checked":
            payload["supplement"] = {
                "state": "needs-selection",
                "message": "索引内找到一项，新增路径尚未检查。确认所需文件后，请以其 target 作为 path 再查。",
            }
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
