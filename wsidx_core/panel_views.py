"""Compact delivery of panel results, keeping query coverage signals."""

from collections import defaultdict


_ROUTE_FIELDS = ("panel", "path", "state", "generation_id", "baseline_integrity", "message", "hint", "exit_code")
_QUERY_FIELDS = (
    "files_indexed", "hits", "total_before_limit", "truncated", "coverage_ratio",
    "artifact_version_ok", "stale", "resolved", "ambiguous", "candidates", "edge_load_mode",
)
_ROW_FIELDS = {
    "search": ("rec", "path", "kind", "match_state", "matched_by"),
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
    if "content_scanned" in record:
        route["content_scanned"] = record["content_scanned"]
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
            rows.append({**item, "record": {key: record[key] for key in fields if key in record}})
        else:
            rows.append(item)
    return [compact_route(snapshot, meta.get(snapshot["panel"])) for snapshot in snapshots], rows


def brief_route(route):
    result = {key: route[key] for key in ("panel", "generation_id", "total_before_limit") if key in route}
    for key in ("truncated", "ambiguous", "candidates"):
        if route.get(key):
            result[key] = route[key]
    integrity = route.get("baseline_integrity")
    if integrity and integrity != "complete":
        result["baseline_integrity"] = integrity
    if route.get("artifact_version_ok") is False:
        result["artifact_version_ok"] = False
    freshness = (route.get("stale_probe") or {}).get("state")
    if route.get("stale"):
        result["freshness"] = "stale"
    elif freshness and freshness != "not-detected":
        result["freshness"] = freshness
    return result


def reference_state(record):
    state = record.get("verification_state") or "unknown"
    return {} if state == "verified" else {"verification_state": state}


def brief_reply(command, routes, replies, cross_state):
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
        if command == "search":
            result["paths"] = [row["path"] for row in rows]
        else:
            expandable = bool(route.get("resolved") and route.get("generation_id"))
            if expandable:
                result["target"] = f"{panel}:{route['resolved']}"
            result["references"] = [
                {"path": row["path"], "line": row["line"], "form": row["form"],
                 **({"item": index} if expandable else {}), **reference_state(row)}
                for index, row in enumerate(rows, 1)
            ]
        output.append(result)
    result = {"rec": "meta", "format": "brief", "partial": False, "routes": output}
    if command == "refs":
        result["cross_panel"] = cross_state
    return result
