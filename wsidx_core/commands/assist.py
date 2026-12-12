"""Project orientation and live checks against a pinned index generation."""

from collections import Counter, defaultdict
from heapq import nsmallest
from os.path import abspath
from pathlib import Path

from wsidx_core.commands.common import direct_scope_ready
from wsidx_core.content_profile import node_type_of
from wsidx_core.edge_access import EDGE_FILE, IncomingEdgeIndex, scan_edges
from wsidx_core.generation_store import close_index_reads, is_sqlite_index
from wsidx_core.freshness import brief_status
from wsidx_core.graph import reference_count, related_import_hint, related_paths, verified_python_import
from wsidx_core.lookup import has_current_prefix, norm, resolve_candidates
from wsidx_core.project_sources import live_check
from wsidx_core.report import cover, emit
from wsidx_core.store import IndexView, index_dir, load_index


PROJECT_FILES = {
    "pyproject.toml", "setup.py", "setup.cfg", "requirements.txt", "pytest.ini",
    "package.json", "tsconfig.json", "cargo.toml", "go.mod", "pom.xml",
    "build.gradle", "build.gradle.kts", "makefile", "dockerfile",
    "compose.yaml", "compose.yml", "docker-compose.yml",
}
ENTRY_NAMES = {"__main__.py", "main.py", "main.go", "main.rs", "main.ts",
               "main.js", "index.js", "index.ts"}


def _entry_name(path, paths):
    name = path.rsplit("/", 1)[-1].lower()
    return (name in ENTRY_NAMES
            or (name.endswith((".cmd", ".bat")) and path[:-4] + ".py" in paths)
            or (name.endswith(".py") and any(path[:-3] + ext in paths for ext in (".cmd", ".bat"))))


def cmd_context(args):
    from wsidx_core.project_metadata import read_project_declarations

    selected = index_dir(args)
    if is_sqlite_index(selected):
        manifest = selected.context_manifest()
        meta = IndexView(selected.meta, None, [], abspath(args.root), selected)
        probe_manifest = None
    else:
        idx = load_index(args, need_edges=False, index_path=selected)
        if not idx:
            return 2
        manifest, _, meta = idx
        probe_manifest = manifest
    directories = Counter()
    kinds = Counter()
    groups = defaultdict(list)
    paths = {record["path"] for record in manifest}
    root = Path(meta.root).resolve()
    for record in manifest:
        path = record["path"]
        directories[path.partition("/")[0] if "/" in path else "."] += 1
        kinds[record["kind"]] += 1
        name = path.rsplit("/", 1)[-1].lower()
        if record["kind"] == "code" and node_type_of(path)[0] == "test":
            role = "test-path"
        elif name in PROJECT_FILES or name.endswith((".sln", ".csproj")):
            role = "project-file"
        elif _entry_name(path, paths):
            role = "entry-name"
        elif record["kind"] == "doc":
            role = "document"
        else:
            continue
        groups[role].append(record)

    task_queries = {}
    if args.task:
        if args.task.startswith("-"):
            task_queries = {"task_files": ["focus", "--", args.task],
                            "task_text": ["search", "--content", "--", args.task]}
        else:
            task_queries = {"task_files": ["focus", args.task],
                            "task_text": ["search", args.task, "--content"]}

    prefix = args._cli_prefix
    if prefix:
        task_queries = {key: [*prefix, *cmd] for key, cmd in task_queries.items()}
    if getattr(args, "brief", False):
        # Keep each kind of orientation clue visible even when tests dominate the tree.
        sections = {}
        for role in ("entry-name", "test-path", "project-file"):
            paths_for_role = groups[role]
            top = nsmallest(min(args.limit, 3), (row["path"] for row in paths_for_role),
                            key=lambda path: (path.count("/"), path))
            sections[role] = {"paths": top, "known": len(paths_for_role)}
        summary = cover(meta, "context", ["manifest:path", "manifest:kind"], 0, man=probe_manifest)
        emit({"rec": "meta", "format": "brief", "files_indexed": len(manifest), "overview": sections,
              **brief_status(summary), **({"next_queries": task_queries} if task_queries else {})})
        return 0

    sections = [{"section": "directory", "known": len(directories)}]
    rows = [{"rec": "row", "section": "directory", "path": name, "files": count}
            for name, count in sorted(directories.items(), key=lambda item: (-item[1], item[0]))[:args.limit]]
    forms = ["manifest:path", "manifest:kind", "manifest:head"]
    for role in ("project-file", "entry-name", "test-path", "document"):
        records = groups[role]
        sections.append({"section": role, "known": len(records)})
        top = nsmallest(args.limit, records, key=lambda item: (item["path"].count("/"), item["path"]))
        for record in top:
            path = record["path"]
            row = {"rec": "row", "section": role, "path": path,
                   "head": record.get("head", ""), "basis": "indexed-name-and-kind"}
            if role == "project-file":
                declarations = read_project_declarations(root, path, paths, args.limit)
                if declarations is not None:
                    row["declared"] = declarations
            rows.append(row)
    total = sum(section["known"] for section in sections)
    next_queries = {
        "reference_lookup": [*prefix, "refs", "<workspace-relative path>"],
        "before_or_after_edit": [*prefix, "check", "<workspace-relative path>"],
        **task_queries,
    }
    if any(row.get("declared", {}).get("state") == "read" for row in rows):
        forms.append("live-project-manifest-declarations")
    emit(cover(meta, "context", forms, len(rows), {
        "files_by_kind": dict(kinds), "sections": sections, "next_queries": next_queries,
    }, total=total, man=probe_manifest))
    for row in rows:
        emit(row)
    return 0


def _resolve_input(root, manifest, records, given, *, exact_path=False):
    try:
        path = (root / norm(given)).resolve().relative_to(root).as_posix()
    except (OSError, ValueError, RuntimeError):
        return {"state": "invalid-path", "input": given}
    if path == ".":
        return {"state": "invalid-path", "input": given}
    if path in records or (root / path).exists():
        return {"path": path}
    if "/" not in path and not exact_path and not has_current_prefix(given):
        match = resolve_candidates(manifest, path)
        if match["ambiguous"]:
            return {"state": "ambiguous-path", "input": given, "candidates": match["candidates"]}
        if match["path"]:
            return {"path": match["path"]}
    return {"path": path}


def _indexed_relations(meta, seeds, depth):
    if not seeds:
        return {}, {"mode": "no-targets", "edges_read": 0}
    if is_sqlite_index(meta.index_dir):
        def load():
            access = {"mode": "sqlite", "targets_read": 0, "edges_read": 0}

            def query(target):
                access["targets_read"] += 1
                for edge in meta.index_dir.edges(target):
                    access["edges_read"] += 1
                    yield edge

            return related_paths(query, seeds, depth), access

        related, access = meta.index_dir.cached("related", (tuple(sorted(seeds)), depth), load)
        return related, dict(access)
    edge_file = Path(meta.index_dir) / EDGE_FILE
    if not edge_file.is_file():
        return {}, {"mode": "no-edges", "edges_read": 0}
    try:
        with edge_file.open("rb") as stream:
            lookup = IncomingEdgeIndex(meta.index_dir, stream,
                                       expected_rows=meta.get("edges"), validate_ranges=True)
            related = related_paths(lookup.for_target, seeds, depth)
            return related, {"mode": "index", "targets_read": lookup.targets_read,
                             "edges_read": lookup.edges_read, "edge_bytes_read": lookup.edge_bytes_read}
    except (OSError, TypeError, ValueError) as exc:
        fallback_reason = f"{type(exc).__name__}: {exc}"
    incoming = defaultdict(list)
    edges_read = 0
    for edge in scan_edges(meta.index_dir):
        edges_read += 1
        if edge["to"] in seeds or verified_python_import(edge):
            incoming[edge["to"]].append(edge)
    related = related_paths(lambda target: incoming.get(target, ()), seeds, depth)
    return related, {"mode": "scan-fallback", "edges_read": edges_read,
                     "fallback_reason": fallback_reason}


def cmd_check(args):
    idx = load_index(args, need_edges=False)
    if not idx:
        return 2
    manifest, _, meta = idx
    if not direct_scope_ready(args, meta):
        return 2
    root = Path(meta.root).resolve()
    records = {record["path"]: record for record in manifest}
    seeds = {}
    from wsidx_core.behavior_tests import find_behavior_tests, labels
    contracts = set()

    def collect_contract(data):
        contracts.update(labels(data))

    inputs = []
    for given in args.paths:
        resolution = _resolve_input(root, manifest, records, given, exact_path=getattr(args, "_exact_path", False))
        path = resolution.get("path")
        if path is None:
            inputs.append({"rec": "row", "section": "target", **resolution})
        elif path not in seeds:
            outcome = live_check(root, path, records.get(path),
                                 collect_contract=None if args.graph_only else collect_contract)
            panel = getattr(args, "_qualified_panel", None)
            if panel and outcome.get("state") == "missing" and given.startswith(panel.path + "/"):
                # Validate the proposed spelling against this exact manifest.
                from wsidx_core.check_arguments import brief_command

                shorter = given[len(panel.path) + 1:]
                if shorter in records:
                    target = f"{panel.id}:{shorter}"
                    outcome["panel_hint"] = {
                        "target": target, "message": "面板已包含此目录，索引中另有该相对路径。",
                        "command": brief_command("check", target, task=args.task, cases=args.cases,
                                                 case_value=args.case_value, graph_only=args.graph_only,
                                                 limit=args.limit, prefix=args._cli_prefix, local=args.local),
                    }
            elif (getattr(args, "_pinned_index", None) is None
                    and ((outcome.get("index_state") == "unindexed" and "/" in path)
                         or (":" in given and outcome.get("state") == "missing"))):
                from wsidx_core.panel_access import owner_hint

                outcome.update(owner_hint(root, given if ":" in given else path,
                                          command="check", task=args.task, cases=args.cases,
                                          case_value=args.case_value,
                                          graph_only=args.graph_only, limit=args.limit, depth=args.depth,
                                          prefix=args._cli_prefix))
            seeds[path] = outcome
            inputs.append({"rec": "row", "section": "target", "path": path, **outcome})

    related, graph_access = _indexed_relations(meta, seeds, args.depth)
    ordered = sorted(related.items(), key=lambda item: (item[1][0], not item[1][2], item[0]))
    snippet_pad = (meta.get("coverage") or {}).get("snippet_pad")
    neighbors = []
    for path, (distance, edge, _) in ordered[:args.limit]:
        neighbors.append({
            "rec": "row", "section": "related", "path": path, "distance": distance,
            "test_path": node_type_of(path)[0] == "test",
            "evidence": {
                **{key: edge[key] for key in ("to", "form", "line", "snippet", "verification_state", "source_reader")
                   if key in edge},
                **reference_count(edge), **related_import_hint(related.get(edge["to"]), distance, edge, snippet_pad),
            },
            **live_check(root, path, records.get(path)),
        })
    issues = {"invalid-path", "ambiguous-path", "missing", "syntax-error", "unreadable"}
    rows = inputs + neighbors
    issue_count = sum(row["state"] in issues for row in rows)
    behavior, selection = [], {"state": "not-requested"}
    if not args.graph_only:
        entries = {path: None for path in seeds if path.endswith((".py", ".pyw"))}
        for path, (distance, edge, verified) in related.items():
            if verified:
                entries[path] = {"to": edge["to"], "line": edge.get("line"), "distance": distance}
        behavior, selection = find_behavior_tests(
            root, records, contracts, args.limit, entries=entries,
            named_entry=not contracts and any(_entry_name(p, records) for p in entries),
            task=getattr(args, "task", None), case_details=getattr(args, "cases", False),
            case_value=args.case_value,
        )
    rows.extend(behavior)
    validation = None
    if args.run:
        from wsidx_core.validation import run_validation

        # All index data for the check is in memory. The validation process
        # can run for a long time or invoke wsidx itself.
        close_index_reads()
        validation = run_validation(root, args.run, args.test_timeout, args.junit_report)
        issue_count += validation["state"] != "passed"
        rows.append(validation)
    forms = ["indexed-incoming-edges", "live-python-syntax", "live-json-syntax"]
    task_search = selection.get("task", {})
    if any("panel_hint" in row for row in inputs) and task_search and not task_search.get("returned"):
        task_search["hint"] = "请先按目标的 panel_hint 查询所属面板，当前结果不含其测试。"
    if task_search.get("terms"):
        forms.append("live-python-test-task-terms")
    total = (len(inputs) + len(related) + selection.get("known", 0)
             + task_search.get("known", 0) + (validation is not None))
    header = cover(meta, "check", forms, len(rows), {
        "issue_count": issue_count, "depth": args.depth, "related_known": len(related),
        "validation_state": validation["state"] if validation else "not-requested",
        "test_execution": validation["test_evidence"]["state"] if validation else "not-requested",
        "related_tests_known": sum(node_type_of(path)[0] == "test" for path in related),
        "graph_basis": "indexed-generation", "graph_access": graph_access,
        "behavior_test_search": selection, "test_selection": "first-pass",
    }, total=total, man=manifest)
    if getattr(args, "brief", False):
        from wsidx_core.check_views import check_summary

        summary = check_summary(header, rows, prefix=args._cli_prefix)
        if getattr(args, "_presentation", None) == "verify":
            from wsidx_core.presentation import review

            review(args._presentation, [summary], prefix=args._cli_prefix)
        emit({"rec": "meta", "cmd": "check", "format": "brief", "generation": header["generation"],
              **summary})
        return 5 if issue_count else 0
    emit(header)
    for row in rows:
        emit(row)
    return 5 if issue_count else 0
