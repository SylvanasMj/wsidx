"""Route workspace questions to the smallest suitable reader."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from wsidx_core.check_views import check_pair
from wsidx_core.content_profile import node_type_of
from wsidx_core.contracts import ARTIFACT_VERSION
from wsidx_core.filesystem_paths import display_path, long_path, workspace_path
from wsidx_core.freshness import relation_rule_status, staleness_probe
from wsidx_core.generation_store import current_index_dir, generation_id_at, index_read_scope, is_sqlite_index, read_manifest
from wsidx_core.graph import reference_count, related_import_hint, related_paths
from wsidx_core.panel_access import PanelRequestError, PanelTree, assert_owned, ready_panel
from wsidx_core.panel_views import first_hop_targets
from wsidx_core.panels import is_basename_query, query_path, relative_path
from wsidx_core.project_sources import live_check
from wsidx_core.store import incoming_edge_reader
from wsidx_core.workspace_scan import SKIP_DIRS, ignored, is_directory_link, load_ignore


_SKIPPED_NAMES = frozenset(map(os.path.normcase, SKIP_DIRS))


def _visible(path, patterns):
    parts = path.split("/")
    return (not any(os.path.normcase(part) in _SKIPPED_NAMES for part in parts[:-1])
            and not any(ignored("/".join(parts[:index]) + "/", patterns) for index in range(1, len(parts)))
            and not ignored(path, patterns))


def _location(tree, panel, path, patterns=None):
    directory = tree.directory(panel)
    path = relative_path(path)
    boundaries = tuple(mount for mount, _ in tree.children(panel))
    if panel.id in tree.errors:
        raise PanelRequestError(tree.errors[panel.id][1])
    resolved = assert_owned(directory, path, boundaries)
    candidate = directory / path
    if patterns is None:
        patterns = load_ignore(directory)
    if not (_visible(path, patterns) and _visible(resolved, patterns) and os.path.isfile(long_path(candidate))):
        return None
    return {"path": candidate.relative_to(tree.root).as_posix(), "target": f"{panel.id}:{path}"}


def _page(engine, rows, limit, total=None, **fields):
    count = len(rows) if total is None else total
    return {"engine": engine, "locations": rows[:limit], "total": count,
            "truncated": count > min(len(rows), limit), **fields}


def _snapshot_storage(tree, routes):
    """Label the actual published snapshots used by the existing exact query."""
    used = set()
    with index_read_scope():
        for route in routes:
            panel = tree.resolve(route["panel"])
            index = current_index_dir(tree.directory(panel))
            if not route.get("generation_id") or generation_id_at(index) != route["generation_id"]:
                return None
            used.add("sqlite" if is_sqlite_index(index) else "jsonl")
    return next(iter(used)) if len(used) == 1 else "mixed"


def _indexed_name(tree, name, limit, run_panel):
    code, records = run_panel("ask", "--all", "--exact", "--brief", f"--limit={limit}", "--", "search", name)
    if code or not records or records[0].get("partial"):
        return None
    routes = records[0]["routes"]
    if any(route.get("freshness") in ("stale", "unknown") or route.get("artifact_version_ok") is False for route in routes):
        return None
    storage = _snapshot_storage(tree, routes)
    if storage is None:
        return None
    found = []
    total = 0
    for route in routes:
        panel = tree.resolve(route["panel"])
        total += route["total_before_limit"]
        for path in route["paths"]:
            location = _location(tree, panel, path)
            if location is None:
                return None
            found.append(location)
    if not found:
        return None
    found.sort(key=lambda row: (row["path"].casefold(), row["path"]))
    gaps = sorted(route["panel"] for route in routes if "baseline_integrity" in route)
    # The locations were checked on disk, but newly created names were not enumerated.
    return _page("sqlite" if storage == "sqlite" else "wsidx", found, limit, total=total,
                 basis="indexed", index_storage=storage, new_paths="not-checked",
                 **({"coverage_gaps": gaps} if gaps else {}))


def _live_names(tree, name):
    found = []
    folded = name.casefold()
    for panel in tree.walk():
        directory = Path(long_path(tree.directory(panel)))
        boundaries = {os.path.normcase(mount) for mount, _ in tree.children(panel)}
        if panel.id in tree.errors:
            raise PanelRequestError(tree.errors[panel.id][1])
        patterns = load_ignore(directory)
        for parent, dirs, files in os.walk(directory, onerror=_raise_error):
            parent = Path(parent)
            relative = parent.relative_to(directory)
            dirs[:] = [name for name in dirs if name not in SKIP_DIRS
                       and os.path.normcase((relative / name).as_posix()) not in boundaries
                       and not ignored((relative / name).as_posix() + "/", patterns)
                       and not is_directory_link(parent / name)]
            for candidate in files:
                if candidate.casefold() == folded:
                    location = _location(tree, panel, (relative / candidate).as_posix(), patterns)
                    if location is not None:
                        found.append(location)
    return sorted(found, key=lambda row: (row["path"].casefold(), row["path"]))


def _raise_error(error):
    raise error


def source_location(root, query):
    """Resolve an explicit live path under the owning panel, never search by basename."""
    tree = PanelTree(root)
    panel_id, separator, selected = query.partition(":")
    if separator:
        return _location(tree, tree.resolve(panel_id), query_path(selected))
    panel, relative = tree.owner(query_path(query))
    return _location(tree, panel, relative)


def locate(root, query, limit, run_panel):
    if is_basename_query(query):
        tree = PanelTree(root)
        name = query_path(query)
        indexed = _indexed_name(tree, name, limit, run_panel)
        return indexed if indexed is not None else _page("filesystem", _live_names(tree, name), limit)
    hit = source_location(root, query)
    return _page("filesystem", [hit] if hit else [], limit)


_LITERAL_LOOKAHEAD_RECORDS = 128
_LITERAL_LOOKAHEAD_BYTES = 256 * 1024
_LITERAL_LOOKAHEAD_FILES = 32


def _literal_match(line):
    item = json.loads(line)
    if item["type"] == "match":
        data = item["data"]
        return data["path"].get("text"), data["line_number"]
    return None, None


def _literal_location(tree, search_root, filename, locations):
    path = Path(filename).relative_to(search_root).as_posix()
    if path not in locations:
        panel, relative = tree.owner(relative_path(path))
        locations[path] = _location(tree, panel, relative)
    return locations[path]


def _literal_lookahead(output, tree, search_root, locations, matches):
    """Sample further Python paths from the same output after proving truncation."""
    remaining = _LITERAL_LOOKAHEAD_BYTES
    checked = set()
    limited = False
    for _ in range(_LITERAL_LOOKAHEAD_RECORDS):
        line = output.readline(remaining + 1)
        if not line:
            return limited
        remaining -= len(line)
        if remaining < 0:
            break
        filename, _ = _literal_match(line)
        if not filename or not filename.endswith(".py") or filename in checked:
            continue
        if len(checked) == _LITERAL_LOOKAHEAD_FILES:
            break
        checked.add(filename)
        try:
            location = _literal_location(tree, search_root, filename, locations)
        except (OSError, ValueError, RuntimeError):
            # An uninspected lead cannot invalidate an already returned page.
            limited = True
            continue
        if location is not None:
            matches.add(location["target"])
    return True


def _literal_check_hint(matches, shown, limited):
    pair = check_pair(tuple(target.split(":", 1)) for target in sorted(matches))
    if not pair:
        return None
    source, test = (":".join(path) if path else None for path in pair)
    hint = {"verification_state": "candidate", "test": {"target": test, "shown": test in shown},
            "method": "filename-pair" if source else "matched-test-file", "sample_limited": limited}
    if source:
        hint["source"] = {"target": source, "shown": source in shown}
    return hint


def literal_locations(root, query, limit, *, check_hint=False):
    if not query or any(character in query for character in "\x00\r\n"):
        raise ValueError("字面查询需要一个非空单行文本")
    rg = shutil.which("rg")
    if rg is None:
        raise RuntimeError("字面查询需要可用的 ripgrep（rg）")
    tree = PanelTree(root)
    # Read only match locations from rg. Do not copy matched text into the response.
    exclude = [piece for name in sorted(SKIP_DIRS) for piece in ("-g", f"!**/{name}/**")]
    search_root = workspace_path(root)
    if display_path(search_root) == search_root:
        search_root = "."
    # CreateProcessW cannot start a child with a deeply nested working directory.
    cwd = root if search_root == "." else None
    argv = [rg, "--no-config", "--json", "--fixed-strings", "--no-follow", "--max-count", str(limit + 1),
            *exclude, "--", query, search_root]
    rows = []
    locations = {}
    with tempfile.TemporaryFile() as output:
        process = subprocess.run(argv, cwd=cwd, stdout=output, stderr=subprocess.PIPE, timeout=20,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if process.returncode not in (0, 1):
            raise OSError(process.stderr.decode("utf-8", "replace")[:240])
        output.seek(0)
        for line in output:
            filename, line_number = _literal_match(line)
            if not filename:
                continue
            location = _literal_location(tree, search_root, filename, locations)
            if location is not None:
                rows.append({**location, "line": line_number})
                if len(rows) > limit:
                    break
        result = _page("rg", rows, limit, basis="rg-ignore-rules-and-workspace-exclusions")
        if result["truncated"]:
            del result["total"]  # One extra match proves truncation without an exact count.
        if check_hint and query.strip():
            shown = {row["target"] for row in result["locations"]}
            matches = shown | {row["target"] for row in rows[limit:]}
            limited = result["truncated"] and _literal_lookahead(output, tree, search_root, locations, matches)
            hint = _literal_check_hint(matches, shown, limited)
            if hint is not None:
                result["check_hint"] = hint
    return result


def _refresh_relations(panel, rules):
    return {"state": rules["state"], "relation_rules": rules, "panel": panel,
            "message": "请在该面板目录刷新关系：已启用的项目用 project update --reconcile，普通面板用 panel maintain。"}


def _reference_page(target, limit, run_panel):
    code, records = run_panel("ask", "--brief", f"--limit={limit}", "--", "refs", target)
    if code or not records or records[0].get("partial"):
        header = records[0] if records else {}
        route = next(iter(header.get("routes", [])), {})
        return {"state": route.get("state", "unavailable"),
                "message": route.get("message") or header.get("message", "关系索引不可用，请核对项目索引")}
    header = records[0]
    [route] = header["routes"]
    if route.get("artifact_version_ok") is False:
        return {"state": "incompatible-index"}
    if rules := route.get("relation_rules"):
        return _refresh_relations(route["panel"], rules)
    if route.get("freshness") in ("stale", "unknown"):
        return {"state": route["freshness"], "reference_page": route, "cross_panel": header["cross_panel"]}
    if not route.get("generation_id"):
        return {"state": "unpinned-index", "reference_page": route, "cross_panel": header["cross_panel"]}
    if os.path.normcase(route.get("target", "")) != os.path.normcase(target):
        return {"state": "target-not-indexed", "message": "索引中没有当前文件的精确路径"}
    return {"state": "ready", "reference_page": route, "cross_panel": header["cross_panel"]}


def _check_status(row):
    result = {}
    if row["state"] not in ("syntax-ok", "unavailable"):
        result["syntax_state"] = row["state"]
    if row.get("index_state") not in (None, "unchanged"):
        result["index_state"] = row["index_state"]
    if row["state"] == "syntax-error" and row.get("line") is not None:
        result["syntax_line"] = row["line"]
    return result


def _impact_row(panel, path, distance, edge, status, proof=None):
    return {"panel": panel, "path": path, "distance": distance, "line": edge.get("line"), "form": edge.get("form"),
            **({"via": edge["to"]} if distance > 1 else {}),
            **({"item": proof} if proof is not None else {}),
            **reference_count(edge), **({"import_hint": edge["import_hint"]} if "import_hint" in edge else {}),
            **({"test": True} if node_type_of(path)[0] == "test" else {}),
            **({"verification_state": edge.get("verification_state") or "unknown"}
               if edge.get("verification_state") != "verified" else {}),
            **_check_status(status)}


def _scoped_index_relations(index, seed, branch, limit, edge_count):
    sqlite = is_sqlite_index(index)
    seen = {"targets_read": 0, "edges_read": 0}
    items = {}
    with incoming_edge_reader(index, expected_rows=edge_count) as incoming:
        def read_branch(destination):
            if sqlite:
                if destination == seed:
                    rows = list(index.edges(seed, source=branch))
                    items.update((edge["form"], index.edge_item(seed, branch, edge["form"])) for edge in rows)
                else:
                    rows = list(index.edges(destination, form="python-import"))
                seen["edges_read"] += len(rows)
            else:
                rows, _ = incoming(destination)
                seen["edges_read"] += len(rows)
                if destination == seed:
                    selected = []
                    for item, edge in enumerate(rows, 1):
                        if edge["from"] == branch:
                            items[edge["form"]] = item
                            selected.append(edge)
                    rows = selected
            seen["targets_read"] += 1
            return rows

        related = related_paths(read_branch, {seed}, 2)
    ordered = sorted(related.items(), key=lambda item: (item[1][0], not item[1][2], item[0]))
    return ordered[:limit], len(ordered), items, seen


def _cross_followup(tree, route, hops, check_routes=()):
    """Only offer cross-panel reads for confirmed first-hop imports on the page."""
    if route["panel"] == "." and not any(tree.children(tree.top)):
        return {}
    plan = next((item.get("cross_from_first_hops", {}) for item in check_routes if item["panel"] == route["panel"]), {})
    targets = (plan["targets"] if plan and plan["generation"] == route["generation_id"]
               else first_hop_targets(route["panel"], hops, brief=True))
    if not targets:
        return {}
    return {"cross_from_first_hops": {"tool": "expand_evidence", "targets": targets,
                                      "arguments": {"view": "cross", "format": "brief",
                                                    "generation": route["generation_id"]}}}


def _scoped_impact(root, target, via, limit):
    tree = PanelTree(root)
    name, _, target_path = target.partition(":")
    panel = tree.resolve(name)
    directory = tree.directory(panel)
    branch = query_path(via)
    with index_read_scope():
        status, active = ready_panel(tree, panel)
        if active is None:
            return {"engine": "wsidx", "state": status["state"], "message": status.get("message", "面板索引不可用")}
        seed = assert_owned(directory, relative_path(target_path), status["panel_boundaries"])
        branch = assert_owned(directory, branch, status["panel_boundaries"])
        if seed == branch:
            raise ValueError("via 需要指定另一个文件作为第一跳")
        index, meta = active
        generation = generation_id_at(index)
        if meta.get("artifact_version") != ARTIFACT_VERSION:
            return {"engine": "wsidx", "state": "incompatible-index"}
        if generation is None:
            return {"engine": "wsidx", "state": "unpinned-index"}
        rules = relation_rule_status(meta)
        if rules:
            return {"engine": "wsidx", **_refresh_relations(panel.id, rules["relation_rules"])}
        sqlite = is_sqlite_index(index)
        manifest = None if sqlite else read_manifest(index)
        record = index.file if sqlite else {row["path"]: row for row in manifest}.get
        seed_record = record(seed)
        if seed_record is None:
            return {"engine": "wsidx", "state": "target-not-indexed"}
        probe = staleness_probe(directory, meta, manifest, index_path=index)
        if probe["state"] in ("unknown", "stale"):
            return {"engine": "wsidx", "state": probe["state"]}

        def load_relations():
            return _scoped_index_relations(index, seed, branch, limit, meta["edges"])

        ordered, total, items, seen = (index.cached("scoped-impact", (seed, branch, limit), load_relations)
                                       if sqlite else load_relations())
        target_status = live_check(directory, seed, seed_record)
        shown = []
        statuses = [target_status]
        # The first row survives pagination because distance is the first sort key.
        first = ordered[0][1] if ordered else None
        snippet_pad = (meta.get("coverage") or {}).get("snippet_pad")
        for path, (distance, edge, _) in ordered:
            check = live_check(directory, path, record(path))
            statuses.append(check)
            evidence = {**edge, **related_import_hint(first, distance, edge, snippet_pad)}
            shown.append(_impact_row(panel.id, path, distance, evidence, check,
                                     items.get(edge["form"]) if distance == 1 else None))
        stale = any(check.get("index_state") == "changed" or check["state"] == "missing" for check in statuses)
        issues = any(check["state"] in ("invalid-path", "missing", "syntax-error", "unreadable") for check in statuses)
        route = {"panel": panel.id, "target": f"{panel.id}:{seed}", "generation_id": generation,
                 "new_paths": "not-checked"}
        if status["baseline_integrity"] != "complete":
            route["baseline_integrity"] = status["baseline_integrity"]
        target_check = _check_status(target_status)
        # Every related path in this scoped traversal starts at this one branch.
        if first and first[2]:
            first_hop = {"state": "verified-import", "line": first[1].get("line"),
                         "local_second_hops": total - 1}
            if total == 1:
                first_hop["message"] = "该代索引已确认第一跳静态导入，当前面板未找到经它到达的第二跳静态导入。"
        elif first:
            edge = first[1]
            first_hop = {"state": "indexed-reference-only", "form": edge.get("form"), "line": edge.get("line"),
                         "verification_state": edge.get("verification_state") or "unknown",
                         "message": "索引记录了第一跳的引用证据。二跳仅沿已确认的静态 Python 导入继续，此处停止。"}
            if not issues and all(check.get("index_state") == "unchanged" for check in statuses):
                first_hop["message"] += "可按 follow_up 查看当前面板内谁引用了这个第一跳文件，再核对来源行。"
                first_hop["follow_up"] = {"tool": "expand_evidence", "arguments": {
                    "view": "refs", "target": f"{panel.id}:{branch}", "generation": generation,
                    "format": "brief", "limit": limit}}
        elif _location(tree, panel, branch) is None:
            first_hop = {"state": "via-not-located", "message": "在当前面板范围内未定位到指定的第一跳文件。"}
        elif record(branch) is None:
            first_hop = {"state": "via-located-unindexed", "message": "第一跳文件已定位，该代索引尚未收录它。"}
        else:
            first_hop = {"state": "via-located-no-verified-import", "message": "第一跳文件已定位，索引未确认它静态导入目标。"}
        return {"engine": "wsidx", "index_storage": "sqlite" if sqlite else "jsonl", "state": "stale" if stale else "ready",
                "reference_page": route, "scope": {"via": branch, "depth": 2}, "first_hop": first_hop,
                "cross_panel": "deferred", **(_cross_followup(tree, route, shown) if not stale else {}),
                "affected": shown, "truncated": total > limit, "graph_access": dict(seen),
                **({"target_check": target_check} if target_check else {}),
                **({"check_has_issues": True} if issues else {})}


def supplement(root, target, include, limit, run_panel, *, via=None):
    if via is not None:
        if include != "impact":
            raise ValueError("via 适用于两层影响查询")
        return _scoped_impact(root, target, via, limit)
    result = _reference_page(target, limit, run_panel)
    if result["state"] != "ready":
        return {"engine": "wsidx", **result}
    route = result["reference_page"]
    tree = PanelTree(root)
    storage = _snapshot_storage(tree, [route])
    if storage is None:
        return {"engine": "wsidx", "state": "snapshot-changed", "message": "查询期间索引有变化，请重新请求"}
    result.update(engine="wsidx", index_storage=storage)
    if include == "references":
        return result

    code, records = run_panel("ask", "--graph-only", f"--limit={limit}", "--", "check", target)
    if code not in (0, 5) or not records or records[0].get("partial"):
        return {**result, "state": "partial", "message": "影响范围未核验完整"}
    if _snapshot_storage(tree, [route]) != storage:
        return {"engine": "wsidx", "state": "snapshot-changed", "message": "查询期间索引有变化，请重新请求"}

    direct_items = {(row["path"], row["line"], row["form"]): row["item"] for row in route["references"]}
    result["reference_page"] = {key: value for key, value in route.items() if key != "references"}
    affected = []
    target_check = {}
    truncated = bool(route.get("truncated")) or any(panel.get("truncated") for panel in records[0].get("related_panels", []))
    for item in records[1:]:
        row = item.get("record", {})
        if row.get("rec") == "meta":
            truncated |= bool(row.get("truncated"))
        if item.get("section") == "reply" and row.get("section") == "target":
            target_check = _check_status(row)
        if item.get("section") == "reply" and row.get("section") == "related":
            edge = row.get("evidence", {})
            proof = direct_items.get((row["path"], edge.get("line"), edge.get("form"))) if row["distance"] == 1 else None
            affected.append(_impact_row(item["panel"], row["path"], row["distance"], edge, row, proof))
        elif item.get("section") == "cross-candidate":
            affected.append({"panel": item["panel"], "path": row["from"], "line": row.get("line"),
                             "verification_state": "candidate"})
    shown = affected[:limit]
    stale = any(row.get("index_state") == "changed" or row.get("syntax_state") == "missing"
                for row in [target_check, *affected])
    return {**result, "state": "stale" if stale else "ready",
            "cross_panel": "candidates-checked" if result["cross_panel"] == "deferred" else result["cross_panel"],
            "affected": shown, "truncated": truncated or len(affected) > limit,
            **(_cross_followup(tree, route, shown, records[0].get("routes", ())) if not stale else {}),
            **({"message": "目标已收录，本次查询未找到已索引的下游。跳过测试前可用源码搜索核对其他调用方式。"}
               if not affected and not stale else {}),
            **({"target_check": target_check} if target_check else {}),
            **({"check_has_issues": True} if code == 5 else {})}
