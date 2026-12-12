"""Compact delivery of panel results, keeping query coverage signals."""

from collections import defaultdict

from wsidx_core.freshness import brief_status
from wsidx_core.graph import reference_count, verified_python_import


def first_hop_targets(panel, rows, *, brief=False):
    """Qualify only displayed, verified first-hop Python imports."""
    targets = []
    for row in rows:
        if row.get("distance") != 1 or row.get("index_state", "unchanged") != "unchanged":
            continue
        # Brief impact rows omit the state only for verified edges.
        edge = ({"form": row.get("form"), "verification_state": row.get("verification_state", "verified")}
                if brief else row["evidence"])
        if verified_python_import(edge):
            targets.append(f"{panel}:{row['path']}")
    return targets


_ROUTE_FIELDS = ("panel", "path", "state", "generation_id", "baseline_integrity", "message", "hint", "exit_code")
_QUERY_FIELDS = (
    "files_indexed", "hits", "total_before_limit", "truncated", "coverage_ratio",
    "artifact_version_ok", "relation_rules", "stale", "resolved", "ambiguous", "candidates", "edge_load_mode",
)
_ROW_FIELDS = {
    "search": ("rec", "path", "kind", "match_state", "matched_by", "content_focus"),
    "refs": ("rec", "path", "to", "form", "line", "verification_state", "resolution", "ambiguous"),
}


def compact_route(status, record=None):
    route = {key: status[key] for key in _ROUTE_FIELDS if key in status}
    if record is None:
        return route
    route.update((key, record[key]) for key in _QUERY_FIELDS if key in record)
    if probe := record.get("stale_probe"):
        route["stale_probe"] = {key: probe[key] for key in ("state", "checked", "changed", "unknown", "error")
                                if key in probe}
    for key in ("content_scanned", "content_unavailable", "content_prefix_only"):
        if key in record:
            route[key] = record[key]
    if doc := record.get("document_content"):
        route["document_content"] = doc.get("counts", {})
    return route


def compact_reply(command, snapshots, replies):
    meta = {}
    rows = []
    for item in replies:
        record = item["record"]
        if record["rec"] == "meta":
            meta[item["panel"]] = record
        elif record["rec"] in ("row", "row2"):
            fields = _ROW_FIELDS[command]
            compact = {key: record[key] for key in fields if key in record}
            if command == "refs":
                compact.update(reference_count(record))
            rows.append({**item, "record": compact})
        else:
            rows.append(item)
    return [compact_route(snapshot, meta.get(snapshot["panel"])) for snapshot in snapshots], rows


def brief_route(route):
    result = {key: route[key] for key in ("panel", "generation_id", "total_before_limit") if key in route}
    for key in ("truncated", "ambiguous", "candidates"):
        if route.get(key):
            result[key] = route[key]
    result.update(brief_status(route))
    return result


def reference_state(record):
    state = record.get("verification_state") or "unknown"
    return {} if state == "verified" else {"verification_state": state}


def content_location(row):
    """Deliver one navigation point; ranking can also match paths or indexed headings."""
    if row.get("content_focus"):
        return {"path": row["path"], **row["content_focus"]}
    match = next((m for m in row["matched_by"] if "content_line" in m), None)
    if match:
        return {"path": row["path"], "line": match["content_line"], "term": match["term"]}
    return {"path": row["path"], "matched_fields": list(dict.fromkeys(m["field"] for m in row["matched_by"]))}


def brief_reply(command, routes, replies, cross_state, *, content=False):
    by_panel = defaultdict(list)
    for row in replies:
        record = row["record"]
        if "path" in record:
            by_panel[row["panel"]].append(record)
    output = []
    for route in routes:
        panel = route["panel"]
        result = brief_route(route)
        rows = by_panel[panel]
        if content:
            if rows and panel != "." and route.get("path"):
                result["path"] = route["path"]
            result["matches"] = [content_location(row) for row in rows]
            result.update((k, route[k]) for k in ("content_scanned", "content_unavailable", "content_prefix_only")
                          if k in route)
        elif command == "search":
            result["paths"] = [row["path"] for row in rows]
        else:
            expandable = bool(route.get("resolved") and route.get("generation_id"))
            if expandable:
                result["target"] = f"{panel}:{route['resolved']}"
            elif route.get("edge_load_mode") == "unresolved":
                result["message"] = "当前面板索引未定位到目标，请先查找文件以确认所属面板和路径。"
            result["references"] = [
                {"path": row["path"], "line": row["line"], "form": row["form"],
                 **({"item": index} if expandable else {}), **reference_count(row), **reference_state(row)}
                for index, row in enumerate(rows, 1)
            ]
        output.append(result)
    result = {"rec": "meta", "format": "brief", "partial": False, "routes": output}
    if command == "refs":
        result["cross_panel"] = cross_state
    return result
