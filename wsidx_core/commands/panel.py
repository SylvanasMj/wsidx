"""Route reads through a panel tree and maintain one owner's index."""

import argparse
import math
import json
import re
import sys
import time
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace

from wsidx_core.build_pipeline import PANEL_ANCHOR_REVISION, analysis_profile, build_index, scan_workspace
from wsidx_core.check_arguments import add_case_options, brief_command, case_error, check_flags
from wsidx_core.content_readers import AnalysisModules
from wsidx_core.contracts import ARTIFACT_VERSION
from wsidx_core.execution import add_execution_options, execution_for
from wsidx_core.file_fingerprint import DEFAULT_CONTENT_CAP_MB
from wsidx_core.filesystem_paths import display_path
from wsidx_core.freshness import baseline_integrity, relation_rule_status, workspace_changes
from wsidx_core.generation_store import generation_id_at, index_read_scope, is_sqlite_index, scan_manifest
from wsidx_core.panel_access import (
    INDEX_ERRORS, PanelRequestError, PanelTree, assert_owned, panel_snapshot, ready_panel,
)
from wsidx_core.panel_links import anchor_candidates, target_keys
from wsidx_core.panel_views import (
    brief_reply, brief_route, compact_reply, compact_route, content_location, first_hop_targets, reference_state,
)
from wsidx_core.panels import (
    PanelBusyError, PanelConfigError, child_directory, is_basename_query, panel_boundaries, panel_id, panel_lock,
    query_path, relative_path, update_mount,
)
from wsidx_core.report import collect_records, cover, emit
from wsidx_core.store import IndexView, load_index
from wsidx_core.workspace_scan import load_ignore


PATH_COMMANDS = ("refs", "check")
READ_COMMANDS = ("context", "search", *PATH_COMMANDS)
EXPAND_VIEWS = ("refs", "cross", "audit")
COMMAND_SCHEMA = {
    "name": "panel", "args": ["register | unregister | list | ask | expand | maintain"],
    "does": "从总面板发现、路由和合并子面板查询。每个面板维护自己的索引。",
}
WORKFLOW = {
    "discover": ["panel", "list"],
    "workspace_overview": ["panel", "ask", "context", "--to", "<panel id>"],
    "brief_content": ["panel", "ask", "search", "<text>", "--content", "--brief"],
    "brief_check": ["panel", "ask", "check", "<panel id>:<path>", "--task", "<test words>", "--brief"],
    "brief_refs": ["panel", "ask", "refs", "<panel id>:<path>", "--brief", "--limit", "5"],
    "task_files": ["panel", "ask", "search", "<keywords>", "--topic", "<registered topic>"],
    "exact_file": ["panel", "ask", "search", "<filename>", "--to", "<panel id>", "--exact"],
    "compact_file": ["panel", "ask", "search", "<filename>", "--to", "<panel id>", "--exact", "--compact"],
    "expand_refs": ["panel", "expand", "refs", "<panel id>:<path>", "--generation", "<routes.generation_id>"],
    "expand_ref_item": ["panel", "expand", "refs", "<routes.target>", "--generation", "<routes.generation_id>",
                        "--item", "<references.item>", "--occurrence", "<位置编号>"],
    "expand_cross": ["panel", "expand", "cross", "<panel id>:<path>", "--generation", "<routes.generation_id>"],
    "expand_audit": ["panel", "expand", "audit", "<panel id>", "--generation", "<routes.generation_id>"],
    "before_or_after_edit": ["panel", "ask", "check", "<panel id>:<workspace-relative path>"],
    "maintenance": ["--root", "<child workspace>", "panel", "maintain"],
    "responses": "routes 和 related_panels 报告所读代际及可用状态。row.panel 标明负责面板，"
                 "row.record 保留原始查询记录。cross-candidate 和 candidate-check 供复核。",
    "compact_response": "简明 search 或 refs 通过 routes 提供范围、代际和状态。"
                        "cross_panel=deferred 表示跨面板候选待展开。"
                        "expand 依据目标代际读取引用或审计。展开跨面板候选时为各来源分别锁定代际。",
    "exit_codes": {"0": "查询完成或维护成功", "2": "路由、参数、数据范围或维护状态待处理",
                   "4": "读取或执行失败，检查已返回的局部结果", "5": "直接查询的 check 发现问题"},
}


class _PanelActionParser(argparse.ArgumentParser):
    def parse_known_args(self, args=None, namespace=None):
        parsed, rest = super().parse_known_args(args, namespace)
        # Older argparse leaves the optional positional after an interleaved
        # flag in "ask search --literal word". Keep unknown flags as errors.
        if (getattr(parsed, "command", None) in READ_COMMANDS and parsed.query is None
                and len(rest) == 1 and not rest[0].startswith("-")):
            parsed.query = rest.pop()
        return parsed, rest


def add_panel_parser(sub):
    panel = sub.add_parser("panel", help="定位用 panel ask search <词> --content --brief，选测用 panel ask check <路径> --task <词> --brief")
    actions = panel.add_subparsers(dest="panel_action", required=True, parser_class=_PanelActionParser)
    register = actions.add_parser("register", help="登记或更新子面板")
    register.add_argument("id", help="面板 ID，例如 后端/登录")
    register.add_argument("directory", help="相对直属父面板的目录")
    register.add_argument("--topic", action="append", default=[], help="查询主题，可重复")
    register.add_argument("--depends-on", action="append", default=[],
                          help="依赖面板的完整 ID，可重复")
    unregister = actions.add_parser("unregister", help="移除一条子面板登记，保留文件和索引")
    unregister.add_argument("id", help="相对当前总面板的完整 ID")
    actions.add_parser("list", help="列出层级和已发布索引状态")

    ask = actions.add_parser("ask", help="先用 --brief 查位置、引用或测试，按需展开原文",
                             description="第一次定位正文用 search <词> --content --brief；查引用用 "
                                         "refs <面板ID:路径> --brief。把引用简报通过管道传给同一工作区的 "
                                         "panel expand refs - --item 1，可读取该项原文。"
                                         "选测用 check <路径> --task <源码短词或测试名> --brief。"
                                         "context <词> --brief 返回任务后续查询，可用 --to 指定面板。")
    ask.add_argument("command", choices=READ_COMMANDS)
    ask.add_argument("query", nargs="?", help="任务词、相对路径或 面板ID:相对路径")
    routes = ask.add_mutually_exclusive_group()
    routes.add_argument("--to", action="append", help="指定完整面板 ID，可重复，. 表示根")
    routes.add_argument("--topic", help="按登记的主题选择面板")
    routes.add_argument("--all", action="store_true", help="查整个树")
    ask.add_argument("--local", action="store_true", help="跳过跨面板候选")
    selection = ask.add_mutually_exclusive_group()
    selection.add_argument("--graph-only", action="store_true", help="check 仅按索引关系选测")
    selection.add_argument("--task", help="check 选测，优先查调用或字符串的同一行，再查测试函数名")
    add_case_options(ask)
    ask.add_argument("--content", action="store_true", help="search 时读取选中面板的正文，默认仅当前根面板")
    mode = ask.add_mutually_exclusive_group()
    mode.add_argument("--exact", action="store_true", help="search 时只匹配完整文件名或相对路径")
    mode.add_argument("--literal", action="store_true", help="search 只查正文中连续的原文，区分大小写，不分词")
    mode.add_argument("--all-terms", action="store_true", help="search 所有词须在同一文件命中，--all 仍表示查所有面板")
    summary = ask.add_mutually_exclusive_group()
    summary.add_argument("--compact", action="store_true", help="search 或 refs 的简明首屏，跨面板引用按需展开")
    summary.add_argument("--brief", action="store_true", help="context 的入口、search 或 refs 的位置、check 的测试与关键证据")
    summary.add_argument("--full", action="store_true", help="context 的完整目录、配置声明和诊断")
    ask.add_argument("--limit", type=int, help="每个面板及其关联结果的展示上限")

    expand = actions.add_parser("expand", help="从指定代际读取完整引用、跨面板候选或审计")
    expand.add_argument("view", choices=EXPAND_VIEWS)
    expand.add_argument("target", help="refs/cross 使用 面板ID:相对路径，audit 使用面板 ID")
    expand.add_argument("--generation", help="首屏代际；用 - 作目标可直接从管道中的 refs 简报读取")
    expand.add_argument("--limit", type=int, default=50, help="引用及候选的显示上限")
    expand.add_argument("--item", type=int, help="refs 中只展开指定编号的关系，从 1 开始")
    expand.add_argument("--occurrence", type=int, help="在 --item 指定的关系内，只取指定位置的原文，从 1 开始")

    maintain = actions.add_parser("maintain", help="检查并按需增量更新当前面板")
    maintain.add_argument("--force", action="store_true", help="全量重建当前面板")
    maintain.add_argument("--interval", type=float, help="前台循环检查的间隔秒数")
    maintain.add_argument("--content-cap-mb", type=float, default=DEFAULT_CONTENT_CAP_MB)
    add_execution_options(maintain)


def _list(tree):
    panels = list(tree.walk())
    names = {panel.id.casefold() for panel in panels}
    rows = []
    for panel in panels:
        status, _ = ready_panel(tree, panel)
        rows.append({"rec": "row", **status, "parent": panel.parent,
                     "topics": panel.topics, "depends_on": panel.depends_on,
                     "unresolved_dependencies": [dep for dep in panel.depends_on
                                                 if dep.casefold() not in names]})
    partial = any(row["state"].startswith(("missing-", "unreadable-")) for row in rows)
    emit({"rec": "meta", "cmd": "panel list", "root": str(tree.root), "panels": len(rows),
          "freshness": "not-checked", "partial": partial})
    for row in rows:
        emit(row)
    return 4 if partial else 0


def _topic_matches(label, query):
    if label.isascii():
        return re.search(r"(?<!\w)" + re.escape(label) + r"(?!\w)", query, re.ASCII) is not None
    return label in query


def _route_query(args):
    """Check the route syntax before consulting the panel registry."""
    query = args.query
    is_path = args.command in PATH_COMMANDS or args.exact
    if args.command == "check" and not query:
        raise PanelRequestError("check 缺少目标。请用 panel ask check 面板名:面板内路径，--task 只指定关键词。")
    if not query and args.command != "context":
        raise PanelRequestError(f"{args.command} 需要查询参数")
    owner = None
    if is_path:
        if ":" in query:
            if args.to or args.topic is not None or args.all:
                raise PanelRequestError("面板限定路径请单独用作路由条件")
            name, query = query.split(":", 1)
            owner = panel_id(name)
        query = query_path(query)
        if query == "-":
            raise PanelRequestError("请直接指定文件路径")
    for name in args.to or ():
        panel_id(name)
    return owner, query, is_path


def _routes(tree, args):
    name, query, is_path = _route_query(args)
    if name is not None:
        return [(tree.resolve(name), query)], "qualified-path"
    if args.to:
        panels = list(dict.fromkeys(tree.resolve(name) for name in args.to))
        return [(panel, query) for panel in panels], "explicit"
    if args.all:
        return [(panel, query) for panel in tree.walk()], "all"
    if args.content and args.topic is None:
        return [(tree.top, query)], "root"
    if args.exact and is_basename_query(args.query) and args.topic is None:
        return [(panel, query) for panel in tree.walk()], "basename"
    if args.topic is not None or (not is_path and query):
        text = (args.topic if args.topic is not None else query).strip().casefold()
        panels = []
        for panel in tree.walk():
            labels = [panel.id.casefold(), panel.id.rsplit("/", 1)[-1].casefold(),
                      *(topic.casefold() for topic in panel.topics)]
            if text in labels or (args.topic is None and any(_topic_matches(x, text) for x in labels)):
                panels.append((panel, query))
        return panels, "topic"
    if is_path:
        return [tree.owner(query)], "workspace-path"
    return [(tree.top, query)], "root"


def _read(parser, dispatch, root, index, command, queries, limit, content=False, *,
          exact_field=None, exact_path=False, reference_offset=None, selected_item=False, overview_brief=False,
          graph_only=False, task=None, cases=False, case_value=None, literal=False, all_terms=False, qualified=None,
          prefix=(), local=False, bind_context=False):
    disabled = [flag for flag in prefix if flag.startswith("--disable-module=")]
    argv = ["--root", str(root), *disabled, command, "--limit", str(limit)]
    if command == "context":
        if overview_brief:
            argv.append("--brief")
        if queries[0]:
            argv.append(f"--task={queries[0]}")
    else:
        if command == "check":
            argv.extend(check_flags(task, cases=cases, case_value=case_value, graph_only=graph_only))
        if literal:
            argv.append("--literal")
        if all_terms:
            argv.append("--all-terms")
        if content:
            argv.append("--content")
        if exact_field:
            argv.extend(["--exact", "--field", exact_field])
        argv.extend(["--", *queries])
    parsed = parser.parse_args(argv)
    # Dispatch runs inside a child. Routed corrections use the caller's root,
    # while commands local to a context record address that child's own index.
    parsed._cli_prefix = ("--root", display_path(root), *disabled) if bind_context else prefix
    parsed.local = local
    parsed._pinned_index = index
    parsed._qualified_panel = qualified
    parsed._exact_path = exact_path
    if reference_offset is not None:
        parsed._reference_offset = reference_offset
        parsed._selected_item = selected_item
        parsed.occurrences = True
    with collect_records() as records:
        code = dispatch[command](parsed)
    return code, records


def _resolved_targets(command, records):
    if command == "refs":
        return [row["resolved"] for row in records if row.get("resolved")]
    return [row["path"] for row in records if row.get("section") == "target"
            and row.get("index_state") in ("unchanged", "changed", "unknown")]


def _ancestor_targets(targets):
    ancestors = defaultdict(list)
    for pairs in targets.values():
        for owner, path in pairs:
            parent = owner.parent
            while parent is not None:
                ancestors[parent.casefold()].append((owner, path))
                parent = (parent.rpartition("/")[0] or ".") if parent != "." else None
    return ancestors


def _cross_replies(tree, targets, command, limit, parser, dispatch, *, profiles, include_generation=False,
                   graph_only=False, task=None, cases=False, case_value=None):
    replies, snapshots = [], []
    checked_owners, blocked_owners = defaultdict(list), set()
    ancestors = _ancestor_targets(targets)
    for panel in tree.walk():
        related = {(owner, path): None for dependency in panel.depends_on
                   for owner, path in targets.get(dependency.casefold(), ())}
        declared = bool(related)
        for item in ancestors.get(panel.id.casefold(), ()):
            related.setdefault(item, panel.path)
        if not related:
            continue
        by_token = defaultdict(list)
        for (owner, path), ancestor_path in related.items():
            for key in set(target_keys(owner.path, path, ancestor_path, profiles.get(owner.id))):
                by_token[key].append((owner.id, path))
        status, active = ready_panel(tree, panel)
        if active is None:
            if declared or status["state"] != "unbuilt":
                snapshots.append(status)
            continue
        index, meta = active
        if include_generation:
            status["generation_id"] = generation_id_at(index)
            status["freshness"] = "not-checked"
            if status["generation_id"] is None:
                status["state"] = "legacy-unpinned"
                snapshots.append(status)
                continue
        try:
            candidates, truncated = ([], False) if meta.get("external_anchors") == 0 else (
                anchor_candidates(index, panel.path, by_token, limit))
            status.update(external_anchors_capped=meta.get("external_anchors_capped"),
                          panel_anchor_revision=(meta.get("analysis_profile") or {}).get("panel_anchor_revision"),
                          truncated=truncated, candidates_shown=len(candidates))
            report_panel = bool(declared or candidates or status["external_anchors_capped"])
            if command == "check":
                owners = {owner.id for owner, _ in related}
                integrity = status["baseline_integrity"]
                status.update(relation_rule_status(meta))
                if meta.get("artifact_version") != ARTIFACT_VERSION:
                    status["artifact_version_ok"] = False
                report_panel |= integrity == "incomplete"
                for owner in owners:
                    if report_panel:
                        checked_owners[owner].append(status)
                    else:
                        checked_owners.setdefault(owner, [])
                if (truncated or status["external_anchors_capped"] or integrity not in ("complete", "incomplete")
                        or status["panel_anchor_revision"] != PANEL_ANCHOR_REVISION
                        or status.get("artifact_version_ok") is False or status.get("relation_rules")):
                    blocked_owners.update(owners)
                else:
                    blocked_owners.update(row["target_panel"] for row in candidates)
            if not report_panel:
                continue
            replies.extend({"rec": "row", "section": "cross-candidate", "panel": panel.id,
                            "record": row} for row in candidates)
            if command == "check" and candidates:
                root = tree.directory(panel)
                paths = list(dict.fromkeys(relative_path(row["from"]) for row in candidates))
                for path in paths:
                    assert_owned(root, path, status["panel_boundaries"])
                code, records = _read(parser, dispatch, root, index, "check", paths, limit,
                                      exact_path=True, graph_only=graph_only, task=task, cases=cases,
                                      case_value=case_value)
                status["check_exit_code"] = code
                if code not in (0, 5):
                    status["state"] = "query-error"
                replies.extend({"rec": "row", "section": "candidate-check", "panel": panel.id,
                                "verification_state": "candidate", "record": row} for row in records)
        except INDEX_ERRORS as exc:
            status.update(state="query-error", message=str(exc))
        snapshots.append(status)
    return replies, snapshots, {owner: panels for owner, panels in checked_owners.items()
                                if owner not in blocked_owners}


def _check_followup(panel, generation, records, panels, *, task=None, limit=None, graph_only=False, cases=False,
                    case_value=None, prefix=()):
    header = records[0]
    if (not generation or header.get("relation_rules") or header.get("artifact_version_ok") is False
            or header.get("stale") or (header.get("stale_probe") or {}).get("state") != "not-detected"):
        return {}
    if not any(row.get("section") == "target" and row.get("index_state") == "unchanged" for row in records):
        return {}
    targets = first_hop_targets(panel, (row for row in records if row.get("section") == "related"))
    if not targets:
        return {}
    message = "本次已查面板的索引未返回直接跨面板候选。"
    plan = {
        "targets": targets, "generation": generation,
        "command": [*prefix, "panel", "expand", "--generation", generation, "--", "cross", targets[0]],
    }
    incomplete = [status["panel"] for status in panels if status["baseline_integrity"] == "incomplete"]
    if incomplete:
        plan["incomplete_panels"] = incomplete
        message += f"{'、'.join(incomplete)} 的索引基线不完整，可能遗漏候选。"
    unscanned = [status["panel"] for status in panels if graph_only or "check_exit_code" not in status]
    if unscanned:
        plan["unscanned_test_panels"] = unscanned
        message += f"本次未扫描 {'、'.join(unscanned)} 的测试正文。"
    if task is not None:
        plan["check_commands"] = [
            brief_command("check", target, task=task, cases=cases, case_value=case_value, limit=limit, prefix=prefix)
            for target in targets[:3]
        ]
    plan["message"] = message + f"可沿已确认的第一跳 {targets[0]} 继续查。"
    return {"cross_from_first_hops": plan}


def _ask_options(args):
    """Validate and normalize ask flags without reading the workspace."""
    if error := case_error(args.task, args.cases, args.case_value):
        raise PanelRequestError(error)
    if args.task is not None and (args.command != "check" or not args.task.strip()):
        raise PanelRequestError("--task 仅适用于 check，需要测试关键词")
    if args.all_terms and args.command != "search":
        raise PanelRequestError("--all-terms 适用于 search")
    if args.literal:
        if args.command != "search" or not (args.query or "").strip():
            raise PanelRequestError("--literal 仅适用于非空的 search 正文查询")
        args.content = True
    if args.graph_only and args.command != "check":
        raise PanelRequestError("--graph-only 适用于 check")
    if args.full and args.command != "context":
        raise PanelRequestError("--full 适用于 context")
    overview_brief = args.command == "context" and (args.brief or not (args.full or args.query or args.compact))
    # A check brief still needs the cross-panel checks. Only project it after collecting them.
    check_brief = args.command == "check" and args.brief
    compact = args.compact or (args.brief and not check_brief) or overview_brief
    limit = args.limit if args.limit is not None else (10 if args.command == "context" or compact else 50)
    if limit < 1:
        raise PanelRequestError("--limit 必须为正整数")
    if args.content and args.command != "search":
        raise PanelRequestError("--content 适用于 search")
    if args.exact and (args.command != "search" or args.content):
        raise PanelRequestError("--exact 适用于按文件名或路径查询的 search")
    if args.brief and args.command == "search" and not (args.exact or args.content):
        raise PanelRequestError("search --brief 需要 --exact 或 --content")
    if compact and args.command not in ("search", "refs") and not overview_brief:
        raise PanelRequestError("--compact 适用于 search 或 refs")
    return overview_brief, check_brief, compact, limit


def _ask(tree, args, parser, dispatch):
    overview_brief, check_brief, compact, limit = _ask_options(args)
    prefix = args._cli_prefix
    ask = [*prefix, "panel", "ask"]
    if args.local:
        ask.append("--local")
    routes, route_by = _routes(tree, args)
    replies, snapshots, targets = [], [], defaultdict(list)
    profiles = {}
    checks = {}
    issues = False
    for panel, query in routes:
        status, active = ready_panel(tree, panel, require_relations=args.command in PATH_COMMANDS)
        snapshots.append(status)
        if active is None:
            continue
        index, meta = active
        if compact or check_brief:
            status["generation_id"] = generation_id_at(index)
        try:
            root = tree.directory(panel)
            exact_field = None
            if args.exact:
                exact_field = "basename" if is_basename_query(args.query) else "path"
            if args.command in PATH_COMMANDS or exact_field == "path":
                assert_owned(root, query, status["panel_boundaries"])
            exact_path = args.command in PATH_COMMANDS and not is_basename_query(args.query)
            bind_context = (args.command == "context" and args._cli_transport
                            and (panel != tree.top or bool(query or prefix)))
            code, records = _read(parser, dispatch, root, index, args.command, [query], limit, args.content,
                                  exact_field=exact_field, exact_path=exact_path,
                                  overview_brief=overview_brief, graph_only=args.graph_only, task=args.task,
                                  cases=args.cases, case_value=args.case_value,
                                  literal=args.literal, all_terms=args.all_terms,
                                  qualified=panel if route_by == "qualified-path" else None,
                                  prefix=prefix, local=args.local, bind_context=bind_context)
            status["exit_code"] = code
            if args.content and not compact and code == 0:
                status["content_scanned"] = records[0]["content_scanned"]
                if len(records) > 1:
                    status["first_match"] = content_location(records[1])
            if code not in (0, 5):
                status["state"] = "query-error"
            issues |= code == 5
            if overview_brief and code == 0 and "next_queries" in records[0]:
                records[0]["next_queries"]["task_text"] = [
                    *ask, f"--to={panel.id}", "--content", "--brief", "--", "search", query]
            if args.command in PATH_COMMANDS and not args.local:
                profiles[panel.id] = meta.get("analysis_profile") or {}
                for path in _resolved_targets(args.command, records):
                    targets[panel.id.casefold()].append((panel, path))
                if args.command == "check" and code == 0 and status["baseline_integrity"] == "complete":
                    checks[panel.id] = (generation_id_at(index), records)
            replies.extend({"rec": "row", "section": "reply", "panel": panel.id, "record": row}
                           for row in records)
        except PanelRequestError as exc:
            status.update(state="invalid-query", message=str(exc))
        except INDEX_ERRORS as exc:
            status.update(state="query-error", message=str(exc))

    cross, related, empty_owners = (_cross_replies(tree, targets, args.command, limit, parser, dispatch,
                                                  profiles=profiles, graph_only=args.graph_only, task=args.task,
                                                  cases=args.cases, case_value=args.case_value)
                                    if targets and not compact else ([], [], {}))
    failures = {status["state"] for status in snapshots + related if status["state"] != "ready"}
    failures.update(state for state, _ in tree.errors.values())
    partial = bool(failures)
    if empty_owners and not partial:
        for route in snapshots:
            owner = route["panel"]
            if owner in checks and owner in empty_owners:
                route.update(_check_followup(owner, *checks[owner], empty_owners[owner], task=args.task,
                                             limit=args.limit, graph_only=args.graph_only, cases=args.cases,
                                             case_value=args.case_value, prefix=prefix))
    summary = {}
    if args.content:
        searched = [status["panel"] for status in snapshots if status.get("exit_code") == 0]
        summary["search_scope"] = {"panels_searched": searched}
        if route_by == "root":
            children = [child.id for _, child in tree.children(tree.top)]
            if children:
                summary["search_scope"]["unsearched_children"] = children
    if args.content and routes and not searched:
        if any(status["state"] == "query-error" for status in snapshots):
            summary["message"] = "正文搜索未能完成。请查看 routes 中的错误信息。"
        else:
            summary["message"] = "所选面板不可查询，未执行正文搜索。请查看 routes 中的状态和维护提示。"
    elif args.content and (not routes or summary["search_scope"].get("unsearched_children")):
        selector = "--all" if routes else "--to=."
        limits = [f"--limit={args.limit}"] if args.limit is not None else []
        flags = ["--literal"] if args.literal else ["--content"]
        if args.all_terms:
            flags.append("--all-terms")
        summary["hint"] = [*ask, *flags, "--brief", selector, *limits, "--", "search", args.query]
        summary["message"] = ("本次正文搜索仅查根面板。用 --all 可继续搜索登记的子面板。"
                              if routes else "未路由到面板，未执行正文搜索。可指定面板重试。")
    if check_brief:
        from wsidx_core.check_views import brief_panel_checks

        task_found = any(r["record"].get("section") in ("behavior-task", "behavior-task-name")
                         for group in (replies, cross) for r in group)
        local_views = brief_panel_checks(snapshots, replies, task_found=task_found, prefix=prefix)
        related_views = brief_panel_checks(related, cross, task_found=task_found, prefix=prefix)
        if getattr(args, "_presentation", None) == "verify":
            from wsidx_core.presentation import review

            review(args._presentation, local_views + related_views, prefix=prefix)
        if args.case_value is not None and related_views:
            matches = [view["panel"] for view in local_views + related_views
                       if view.get("scan", {}).get("task", {}).get("case_lookup", {}).get("state") == "matched"]
            if matches:
                summary["case_match_panels"] = matches
        emit({"rec": "meta", "format": "brief", "command": "check", "partial": partial, "matched": bool(routes),
              **summary,
              "routes": local_views, "related_panels": related_views,
              **({"route_errors": tree.errors} if tree.errors else {}),
              **({"hint": [*prefix, "panel", "list"]} if not routes else {})})
        if failures.intersection(("query-error", "unreadable-index", "unreadable-registry")):
            return 4
        return 2 if partial or not routes else (5 if issues else 0)
    if args.content and not partial:
        from wsidx_core.check_views import suggest_check

        matches = ((r["panel"], r["record"]["path"]) for r in replies if "path" in r["record"])
        summary.update(suggest_check(args.query, matches, prefix=prefix, local=args.local))
        if getattr(args, "_presentation", None):
            from wsidx_core.presentation import advise

            advise(args._presentation, summary, args.query)
    if overview_brief:
        if not routes and args.query and args.topic is None:
            summary["hint"] = [*ask, "--brief", "--to=.", f"--limit={limit}", "--", "context", args.query]
        summaries = {reply["panel"]: reply["record"] for reply in replies}
        for route in snapshots:
            route.update({k: v for k, v in summaries.get(route["panel"], {}).items() if k not in ("format", "rec")})
        emit({"rec": "meta", "format": "brief", "partial": partial,
              "routes": [{k: v for k, v in route.items() if k not in ("panel_boundaries", "exit_code")}
                         for route in snapshots],
              **({"expand_view": "audit"} if any(route.get("generation_id") for route in snapshots) else {}),
              **({"route_errors": tree.errors} if tree.errors else {}), **summary})
        if failures.intersection(("query-error", "unreadable-index", "unreadable-registry")):
            return 4
        return 2 if partial or not routes else 0
    if compact:
        snapshots, replies = compact_reply(args.command, snapshots, replies)
        pinned = {route["panel"].casefold() for route in snapshots if route.get("generation_id")}
        cross_state = "deferred" if pinned.intersection(targets) else ("unavailable" if targets else "not-queried")
        if args.brief and not partial and routes:
            brief = brief_reply(args.command, snapshots, replies, cross_state, content=args.content)
            if args.content:
                routes_brief = brief.pop("routes")
                brief.update(route_by=route_by, **summary, routes=routes_brief)
            if args.command == "refs" and len(brief["routes"]) == 1:
                route = brief["routes"][0]
                if route.get("target") and route["references"]:
                    brief["expand_from_stdin"] = [*prefix, "panel", "expand", "refs", "-", "--item", "1"]
            emit(brief)
            return 0
        summary.update(format="compact", cross_panel=cross_state, expand_views=EXPAND_VIEWS if pinned else [])
    emit({"rec": "meta", "cmd": "panel ask", "command": args.command, "query": args.query,
          "route_by": route_by, "routes": snapshots, "related_panels": related,
          "route_errors": [{"panel": panel, "state": state, "message": message}
                           for panel, (state, message) in tree.errors.items()],
          "partial": partial, "matched": bool(routes),
          **summary,
          **({"hint": [*prefix, "panel", "list"]} if not routes and "hint" not in summary else {})})
    for row in replies + cross:
        emit(row)
    if failures.intersection(("query-error", "unreadable-index", "unreadable-registry")):
        return 4
    return 2 if partial or not routes else (5 if issues else 0)


def _selected_evidence(record, item, occurrence):
    positions = (record, *record.get("additional_occurrences", ()))
    indexed = enumerate(positions, 1)
    if occurrence is not None:
        if occurrence > record["count"]:
            raise PanelRequestError(f"位置编号 {occurrence} 超出该关系的 {record['count']} 个位置")
        if occurrence > len(positions):
            raise PanelRequestError(f"索引未保存位置 {occurrence} 的原文，重建后可补齐")
        indexed = ((occurrence, positions[occurrence - 1]),)
    fields = ("line", "snippet", "token_literal", "token_offset", "column", "definition")
    return {"rec": "row", "item": item, "path": record["path"], "form": record["form"],
            "count": record["count"], "occurrences_complete": record["occurrences_complete"],
            **reference_state(record),
            "occurrences": [{"occurrence": index, **{key: row[key] for key in fields if row.get(key) is not None}}
                            for index, row in indexed]}


def _expand(tree, args, parser, dispatch):
    if args.target == "-":
        if args.generation or args.view != "refs":
            raise PanelRequestError("管道只接收 refs 简报，代际由简报提供")
        try:
            brief = json.load(sys.stdin)
            routes = brief["routes"]
            if brief.get("format") != "brief" or brief.get("partial") is not False or len(routes) != 1:
                raise ValueError
            args.target, args.generation = routes[0]["target"], routes[0]["generation_id"]
            if not all(isinstance(v, str) and v for v in (args.target, args.generation)):
                raise ValueError
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            raise PanelRequestError("需要一个包含唯一引用目标及代际的完整 refs 简报") from exc
    if not args.generation:
        raise PanelRequestError("请提供 --generation 或从管道传入 refs 简报")
    if args.limit < 1:
        raise PanelRequestError("--limit 必须为正整数")
    if args.item is not None and (args.view != "refs" or args.item < 1):
        raise PanelRequestError("--item 只适用于 refs，并且必须为正整数")
    if args.occurrence is not None and (args.item is None or args.occurrence < 1):
        raise PanelRequestError("--occurrence 需要 --item，并且必须为正整数")
    name, separator, path = args.target.partition(":")
    if args.view == "audit":
        if separator:
            raise PanelRequestError("audit 需要面板 ID")
    elif not separator:
        raise PanelRequestError("展开引用需要 面板ID:相对路径")
    else:
        path = query_path(path)
    panel = tree.resolve(name)
    root = tree.directory(panel)
    status, active = ready_panel(tree, panel, args.generation)
    status["generation_id"] = args.generation
    header = {"rec": "meta", "cmd": "panel expand", "view": args.view, "routes": [status]}
    if active is None:
        emit({**header, "partial": True})
        return 4 if status["state"] == "unreadable-index" else 2
    index, meta = active
    if args.view == "audit":
        view = IndexView(meta, None, None, str(root), index)
        audit = cover(view, "panel expand", ["manifest"], meta.get("files", 0))
        emit({**audit, **header, "partial": False})
        return 0

    assert_owned(root, path, status["panel_boundaries"])
    if args.view == "refs":
        limit, offset = (1, args.item - 1) if args.item is not None else (args.limit, 0)
        code, records = _read(parser, dispatch, root, index, "refs", [path], limit, exact_path=True,
                              reference_offset=offset, selected_item=args.item is not None)
        query_meta = next((record for record in records if record["rec"] == "meta"), {})
        if code == 0 and query_meta.get("resolved") != path:
            raise PanelRequestError("该路径不在指定代际内，请使用首屏返回的完整相对路径")
        if code == 0 and args.item is not None:
            record = next((row for row in records if row["rec"] == "row"), None)
            if record is None:
                total = query_meta.get("total_before_limit", 0)
                raise PanelRequestError(f"关系编号 {args.item} 超出该目标的 {total} 条关系")
            evidence = _selected_evidence(record, args.item, args.occurrence)
            route = brief_route(compact_route(status, query_meta))
            route.pop("truncated", None)
            emit({"rec": "meta", "format": "brief", "target": f"{panel.id}:{path}", "partial": False,
                  "selection": "occurrence" if args.occurrence else "relation", "text_form": "indexed-snippet",
                  "routes": [route]})
            emit(evidence)
            return 0
        emit({**header, "routes": [compact_route(status, query_meta)], "target": path, "partial": code != 0})
        for record in records:
            if record["rec"] != "meta":
                emit({"rec": "row", "section": "reply", "panel": panel.id, "record": record})
        return code

    present = (index.file(path) is not None if is_sqlite_index(index)
               else any(record["path"] == path for record in scan_manifest(index)))
    if not present:
        raise PanelRequestError("该路径不在指定代际内，请使用首屏返回的完整相对路径")
    rows, related, _ = _cross_replies(tree, {panel.id.casefold(): [(panel, path)]}, "refs",
                                      args.limit, parser, dispatch, include_generation=True,
                                      profiles={panel.id: meta.get("analysis_profile") or {}})
    failures = {source["state"] for source in related if source["state"] != "ready"}
    failures.update(state for state, _ in tree.errors.values())
    emit({**header, "target": path, "related_panels": related, "partial": bool(failures),
          "route_errors": [{"panel": owner, "state": state, "message": message}
                           for owner, (state, message) in tree.errors.items()]})
    for row in rows:
        emit(row)
    if failures.intersection(("query-error", "unreadable-index", "unreadable-registry")):
        return 4
    return 2 if failures else 0


def _maintain_once(root, args, force):
    boundaries = panel_boundaries(root)
    patterns = load_ignore(root)
    meta = {}
    scan = None
    reason = "force" if force else "unbuilt"
    if not force:
        try:
            index, meta, reason = panel_snapshot(root, boundaries)
        except INDEX_ERRORS:
            reason = "unreadable-index"
    header = {"rec": "meta", "cmd": "panel maintain", "root": str(root),
              "panel_boundaries": boundaries, "generation_before": meta.get("generation")}
    modules = AnalysisModules(args.disable_module)
    execution = execution_for(args, "maintain")
    if reason == "ready":
        profile = analysis_profile(args.content_cap_mb, modules, boundaries, panel_anchors=True, root=root)
        if profile != meta.get("analysis_profile"):
            reason = "profile-changed"
        elif patterns != (meta.get("coverage") or {}).get("ignore_patterns"):
            reason = "ignore-changed"
        else:
            scan = scan_workspace(str(root), patterns, boundaries)
            manifest, _, _ = load_index(SimpleNamespace(root=str(root)), need_edges=False, index_path=index)
            changes = workspace_changes(str(root), manifest, scan["files"], execution)
            changed = bool(changes["changed"] or changes["missing"] or changes["new"])
            if scan["diagnostics"]["enumeration_errors"] or not changed:
                unknown = (changes["unknown"] or scan["diagnostics"]["enumeration_errors"]
                           or baseline_integrity(meta) != "complete")
                emit({**header, "state": "unknown" if unknown else "consistent", "rebuilt": False,
                      "generation": meta.get("generation"),
                      "changes": {key: len(paths) for key, paths in changes.items()},
                      "enumeration_errors": len(scan["diagnostics"]["enumeration_errors"])})
                return 2 if unknown else 0
            reason = "workspace-changed"
    result = build_index(
        root, content_cap_mb=args.content_cap_mb, modules=modules, boundaries=boundaries,
        incremental=reason in ("ignore-changed", "workspace-changed"),
        workspace_scan=scan, panel_anchors=True, execution=execution,
        recover_storage=force,
    )
    published = result.meta
    emit({**header, "state": "rebuilt", "reason": reason, "rebuilt": True,
          "generation": published.get("generation"), "incremental": published.get("incremental"),
          "baseline_integrity": baseline_integrity(published)})
    for row in result.records:
        emit({"rec": "row", "section": "build", "record": row})
    return 0


def _maintain(root, args):
    for flag, value in (("--interval", args.interval), ("--content-cap-mb", args.content_cap_mb)):
        if value is not None and (not math.isfinite(value) or value <= 0):
            raise PanelRequestError(f"{flag} 必须为正的有限值")
    try:
        force = args.force
        while True:
            try:
                with panel_lock(root), index_read_scope():
                    code = _maintain_once(root, args, force)
                force = False
            except PanelBusyError as exc:
                emit({"rec": "meta", "cmd": "panel maintain", "root": str(root),
                      "state": "busy", "rebuilt": False, "message": str(exc)})
                code = 2
            if args.interval is None:
                return code
            sys.stdout.flush()
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0


def cmd_panel(args, parser, dispatch):
    root = Path(args.root).resolve()
    action = args.panel_action
    try:
        if not root.is_dir():
            raise PanelRequestError(f"工作区目录不可用：{root}")
        tree = PanelTree(root)
        if action == "ask":
            return _ask(tree, args, parser, dispatch)
        if action == "expand":
            return _expand(tree, args, parser, dispatch)
        if action == "list":
            return _list(tree)
        if action == "maintain":
            return _maintain(root, args)
        name = panel_id(args.id)
        if name == ".":
            raise PanelRequestError("请选择一个子面板")
        parent, _, leaf = name.rpartition("/")
        owner = tree.resolve(parent or ".")
        if owner != tree.top:
            child_directory(root, owner.path)
        if action == "register":
            if name.casefold() in {item.strip().casefold() for item in args.depends_on}:
                raise PanelRequestError("面板依赖需要指向其他面板")
            update_mount(tree.directory(owner), leaf, args.directory, args.topic, args.depends_on)
        else:
            update_mount(tree.directory(owner), leaf)
        emit({"rec": "meta", "cmd": f"panel {action}", "panel": name, "parent": owner.id,
              "root": str(root), "ok": True})
        return 0
    except (PanelBusyError, PanelConfigError, PanelRequestError, FileNotFoundError, NotADirectoryError) as exc:
        emit({"rec": "meta", "cmd": f"panel {action}", "root": str(root), "ok": False,
              "message": str(exc), "exit_code": 2})
        return 2
