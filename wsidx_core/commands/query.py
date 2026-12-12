"""Query commands: find, search, show, why, stats, stale."""

import os
import time
from collections import Counter, defaultdict

from wsidx_core.content_profile import HEAD_CAP_MB
from wsidx_core.content_readers import AnalysisModules, CONTENT_MODULES, record_content_state
from wsidx_core.edge_access import scan_edges
from wsidx_core.file_fingerprint import DEFAULT_CONTENT_CAP_MB
from wsidx_core.filesystem_paths import display_path
from wsidx_core.freshness import brief_status, workspace_changes
from wsidx_core.generation_store import is_sqlite_index
from wsidx_core.lookup import has_current_prefix, norm, resolve_candidates
from wsidx_core.report import cover, emit, note
from wsidx_core.search import (
    content_coverage, content_focus, locate_content, match_fields, search_norm, search_terms, _search_field_values,
)
from wsidx_core.store import IndexView, incoming_edge_reader, index_dir, load_index
from wsidx_core.workspace_scan import load_ignore, walk


def _next_check(args, text, paths):
    if getattr(args, "_pinned_index", None) is not None:
        return {}  # The panel router combines visible source and test matches across panels.
    from wsidx_core.check_views import suggest_check

    summary = suggest_check(text, ((None, path) for path in paths), prefix=args._cli_prefix)
    if getattr(args, "_presentation", None):
        from wsidx_core.presentation import advise

        advise(args._presentation, summary, text)
    return summary


def _local_content_scope(args, meta, command):
    if getattr(args, "_pinned_index", None) is not None:
        return {}  # The panel router reports its own search scope.
    from wsidx_core.panels import PanelConfigError, indexed_boundaries, read_mounts

    scope = {"panels_searched": ["."]}
    try:
        mounts = read_mounts(meta.root)
    except PanelConfigError:
        scope["message"] = "本次仅查当前面板索引。子面板登记表无法读取，可用 panel list 查看状态。"
        scope["hint"] = ["--root", display_path(meta.root), "panel", "list"]
        return {"search_scope": scope}
    if indexed_boundaries(meta) != sorted(mount.directory for mount in mounts):
        scope["message"] = "本次使用的索引与当前子面板登记范围不一致。可用 panel list 查看维护提示。"
        scope["hint"] = ["--root", display_path(meta.root), "panel", "list"]
        return {"search_scope": scope}
    if not mounts:
        return {"search_scope": scope} if getattr(args, "brief", False) else {}

    scope["unsearched_children"] = [mount.name for mount in mounts]
    scope["message"] = "本次仅查当前面板索引。"
    limit = [f"--limit={args.limit}"]
    disabled = [f"--disable-module={name}" for name in getattr(args, "disable_module", ())]
    kind = [f"--kind={args.kind}"] if args.kind else []
    if command == "search":
        flags = ["--literal"] if getattr(args, "literal", False) else ["--content"]
        if args.all_terms:
            flags.append("--all-terms")
            scope["message"] += "此处 --all 表示同时匹配所有词，不会进入子面板。"
        if not (args.scope or args.field or args.no_fuzzy or kind or disabled) and args.limit > 0:
            scope["message"] += "用 panel ask --all 可继续搜索登记的子面板。"
            scope["hint"] = ["--root", display_path(meta.root), "panel", "ask", "--all", "--brief",
                             *flags, *limit, "--", "search", args.query]
            return {"search_scope": scope}
        options = [f"--{name}={value}" for name, value in (("scope", args.scope), ("field", args.field))
                   if value is not None]
        if args.no_fuzzy:
            options.append("--no-fuzzy")
        if getattr(args, "brief", False):
            options.append("--brief")
        query = ["search", *flags, *options, *kind, *limit, "--", args.query]
    else:
        flags = ["--content"] if args.content else []
        if getattr(args, "brief", False):
            flags.append("--brief")
        query = ["find", *flags, *kind, *limit, "--", args.word]
    scope["message"] += "可在指定子面板重跑此查询。"
    scope["child_queries"] = {
        mount.name: ["--root", display_path(os.path.join(meta.root, mount.directory)), *disabled, *query]
        for mount in mounts
    }
    return {"search_scope": scope}


def cmd_find(args):
    idx = load_index(args, need_edges=False)
    if not idx:
        return 2
    man, _, meta = idx
    q = args.word.lower()
    forms = ["path", "head(摘要)"] + (["content(正文)"] if args.content else [])
    modules = AnalysisModules(getattr(args, "disable_module", ())) if args.content else None
    content_diag = {}
    rows = []
    for r in man:
        if args.kind and r["kind"] != args.kind:
            continue
        why = None
        if q in r["path"].lower():
            why = "path"
        elif q in (r.get("head") or "").lower():
            why = "head"
        if why is None and args.content:
            txt, state = modules.read(os.path.join(meta.root, r["path"]), size=r.get("size"))
            record_content_state(content_diag, r, state)
            if txt and q in txt.lower():
                why = "content"
        if why:
            rows.append((why, r))
    # ★ 排序：(匹配位置优先级, 大小降序)
    #   ★ 2026-09-27 改：兜底值由魔数 `9` 改为 `len(order)`
    #     —— 原写法要读者自己判断"9 比所有 order 值都大吗"，改后**自明**：
    #     未知匹配类型排在所有已知类型之后 ✓
    order = {"path": 0, "head": 1, "content": 2}
    rows.sort(key=lambda x: (order.get(x[0], len(order)), -x[1]["size"]))
    total = len(rows)
    rows = rows[:args.limit]
    brief = getattr(args, "brief", False)
    if args.content or brief:
        content_diag.update(_local_content_scope(args, meta, "find"))
    if args.content:
        content_diag.update(_next_check(args, args.word, (r["path"] for _, r in rows)))
    header = cover(meta, "find", forms, len(rows),
                   {"query": args.word, "kind_filter": args.kind, **content_diag}, total=total, man=man)
    if brief:
        emit({"rec": "meta", "cmd": "find", "format": "brief", "query": args.word,
              "fields": forms, "kind_filter": args.kind, "hits": len(rows), "total_before_limit": total,
              "truncated": total > len(rows), **brief_status(header), **content_diag,
              "matches": [{"path": r["path"], "matched_in": why} for why, r in rows]})
        return 0
    emit(header)
    if total > len(rows):
        note("★ 结果【不完整】：共命中 %d 条，只显示 %d 条 ⇒ 加 --limit %d，或缩小查询"
             % (total, len(rows), total))
    for why, r in rows:
        emit({"rec": "row", "path": r["path"], "kind": r["kind"],
              "size": r["size"], "ext": r["ext"], "matched_in": why,
              "head": r.get("head", "")})
    if not rows:
        note("★ 0 命中。★ 这不代表「不存在」—— 见上面 meta 行的 notice。")
    return 0


def _exact_search(args, manifest, meta):
    query = norm(args.query).casefold()
    field = args.field or ("path" if "/" in query or has_current_prefix(args.query) else "basename")
    scope = norm(args.scope).rstrip("/").casefold() if args.scope else ""
    matches = []
    candidates = meta.index_dir.exact(query, field) if manifest is None else manifest
    for record in candidates:
        path = record["path"].casefold()
        name = path.rsplit("/", 1)[-1] if field == "basename" else path
        if name != query or (args.kind and record["kind"] != args.kind):
            continue
        if not scope or path == scope or path.startswith(scope + "/"):
            matches.append(record)
    matches.sort(key=lambda record: (record["path"].casefold(), record["path"]))
    shown = matches[:args.limit]
    emit(cover(meta, "search", [f"manifest:{field}"], len(shown), {
        "query": args.query, "mode": "EXACT", "fields": [field], "scope": args.scope,
        "fuzzy": False, "ambiguous": len(matches) > 1,
    }, total=len(matches), man=manifest))
    for record in shown:
        emit({"rec": "row", "path": record["path"], "kind": record["kind"],
              "match_state": "candidate", "matched_by": [{"term": args.query, "field": field, "method": "exact"}],
              "score": 1.0})
    if len(matches) > len(shown):
        note("★ 精确搜索已截断：共 %d 条，只显示 %d 条" % (len(matches), len(shown)))
    return 0


def cmd_search(args):
    """Lexical candidate search.  This command never reads or writes edges."""
    exact = getattr(args, "exact", False)
    selected = index_dir(args) if exact else None
    if is_sqlite_index(selected):
        meta = IndexView(selected.meta, None, [], os.path.abspath(args.root), selected)
        return _exact_search(args, None, meta)
    idx = load_index(args, need_edges=False, index_path=selected)
    if not idx:
        return 2
    man, _, meta = idx
    if exact:
        return _exact_search(args, man, meta)
    literal = getattr(args, "literal", False)
    terms = [(args.query, args.query)] if literal else search_terms(args.query)
    fields = [args.field] if args.field else ["path", "basename", "head"]
    if literal:
        fields = ["content"]
    elif args.content and "content" not in fields:
        fields.append("content")
    modules = AnalysisModules(getattr(args, "disable_module", ())) if "content" in fields else None
    scope = search_norm(args.scope).rstrip("/") if args.scope else None
    candidates = []
    frequency = Counter()
    content_diag = {"content_scanned": 0, "content_bytes_read": 0}
    by_ext = defaultdict(Counter)
    for record in man:
        path_norm = search_norm(record.get("path"))
        if scope and not (path_norm == scope or path_norm.startswith(scope + "/")):
            continue
        if args.kind and record.get("kind") != args.kind:
            continue
        values = _search_field_values(record, fields, meta.root, modules, content_diag, by_ext)
        matched, coverage, tier, score = match_fields(terms, values, literal=literal, fuzzy=not args.no_fuzzy)
        if not matched or (args.all_terms and len(matched) != len(terms)):
            continue
        text = None if record.get("ext") in CONTENT_MODULES else values.get("content")
        proximity, joint = locate_content(text, args.query, matched, len(terms), frequency)
        rank = (-coverage, proximity, tier, -score, path_norm, record["path"])
        candidates.append((rank, score, matched, record, joint))
    candidates.sort(key=lambda x: x[0])
    total = len(candidates)
    shown = candidates[:args.limit]
    if "content" in fields:
        first_ext = (shown[0][3].get("ext") or "no_extension") if shown else None
        content_diag.update(content_coverage(content_diag, by_ext, first_ext))
        content_diag.update(_local_content_scope(args, meta, "search"))
        content_diag.update(_next_check(args, args.query, (r[3]["path"] for r in shown)))
    forms = ["content:body" if field == "content" else f"manifest:{field}" for field in fields]
    header = cover(meta, "search", forms, len(shown), {
        "query": args.query, "terms": [x[0] for x in terms],
        "mode": "LITERAL" if literal else "ALL" if args.all_terms else "ANY", "fields": fields,
        "scope": args.scope, "fuzzy": not (literal or args.no_fuzzy),
        **content_diag,
        "content_cap_bytes": int(DEFAULT_CONTENT_CAP_MB * 1024 * 1024),
    }, total=total, man=man)

    def search_row(candidate):
        _, score, matched, record, joint = candidate
        focus = joint or content_focus(matched, frequency)
        return {"rec": "row", "path": record["path"], "kind": record["kind"],
                "match_state": "candidate", "matched_by": matched,
                **({"content_focus": focus} if focus else {}), "score": round(score, 4)}

    if getattr(args, "brief", False):
        from wsidx_core.panel_views import CONTENT_FIELDS, content_location

        keys = ("cmd", "query", "search_scope", "scope", "mode", "fields", "hits", "total_before_limit", "truncated",
                *CONTENT_FIELDS, "next_check", "next_step")
        emit({"rec": "meta", "format": "brief", **{key: header[key] for key in keys if key in header},
              **brief_status(header), "matches": [content_location(search_row(candidate)) for candidate in shown]})
        return 0

    emit(header)
    for candidate in shown:
        emit(search_row(candidate))
    if total > len(shown):
        note("★ search 候选已截断：共 %d 条，只显示 %d 条" % (total, len(shown)))
    return 0


def cmd_show(args):
    idx = load_index(args, need_edges=False)
    if not idx:
        return 2
    man, _, meta = idx
    inbound, outbound = Counter(), Counter()
    endpoints = (meta.index_dir.edge_endpoints() if is_sqlite_index(meta.index_dir) else
                 ((edge["from"], edge["to"]) for edge in scan_edges(meta.index_dir)))
    for source, target in endpoints:
        inbound[target] += 1
        outbound[source] += 1
    for q in args.paths:
        rc = resolve_candidates(man, q)
        if rc["ambiguous"]:
            pick = getattr(args, "pick", None)
            if pick:
                if pick < 1 or pick > len(rc["candidates"]):
                    emit(cover(meta, "show", ["manifest"], 0,
                               {"query": q, "ambiguous": True,
                                "candidates": rc["candidates"], "pick_invalid": pick}, man=man))
                    note("★ --pick %d 超出候选范围（共 %d 个）" % (pick, len(rc["candidates"])))
                    continue
                p = rc["candidates"][pick - 1]
            else:
                emit(cover(meta, "show", ["manifest"], 0,
                           {"query": q, "ambiguous": True, "candidates": rc["candidates"]}, man=man))
                note("★ 查询 %r 命中 %d 个同名/同后缀文件 ⇒ 不猜，未返回任何行。"
                     "请用完整路径或 --pick N。" % (q, len(rc["candidates"])))
                continue
        else:
            p = rc["path"]
        r = next((x for x in man if x["path"] == p), None)
        emit(cover(meta, "show", ["manifest"], 1 if r else 0, {"query": q}, man=man))
        if not r:
            note("★ 清单里没有 %r。★ 它可能被 .wsidxignore 排除，或被当作不存在 —— 两者不同 ✗✓" % q)
            continue
        r2 = dict(r)
        r2.update({"rec": "row", "referenced_by": inbound[p], "references": outbound[p]})
        emit(r2)
    return 0


def cmd_why(args):
    """★ 口径解释：把「它为什么在索引里 / 为什么匹配」摊开给人看 ✓"""
    idx = load_index(args, need_edges=False)
    if not idx:
        return 2
    man, _, meta = idx
    with incoming_edge_reader(meta.index_dir, expected_rows=meta.get("edges")) as read_target:
        return _emit_why(args, man, meta, read_target)


def _emit_why(args, man, meta, read_target):
    for q in args.paths:
        rc = resolve_candidates(man, q)
        if rc["ambiguous"]:
            emit(cover(meta, "why", ["manifest", "edges.jsonl"], 0,
                       {"query": q, "ambiguous": True, "candidates": rc["candidates"]}, man=man))
            note("★ 查询 %r 命中 %d 个同名/同后缀文件 ⇒ 不猜。请用完整路径。" % (q, len(rc["candidates"])))
            continue
        p = rc["path"]
        emit(cover(meta, "why", ["manifest", "edges.jsonl"], 1 if p else 0, {"query": q}, man=man))
        if not p:
            note("★ 不在清单里。逐条排查：① 是否被 .wsidxignore 命中？② 是否在 SKIP_DIRS 里？"
                 "③ 路径是否写错？ —— 以上三种「不在索引里」含义完全不同 ✗✓")
            continue
        r = next(x for x in man if x["path"] == p)
        inb, _ = read_target(p)
        emit({"rec": "row", "path": p, "in_manifest_because": "walk() 遍历到且未被排除",
              "ext": r["ext"], "kind": r["kind"], "size": r["size"],
              "摘要来源": "docstring/首行（≤%.0fMB 的文本文件才抽）" % HEAD_CAP_MB,
              "被引用次数": len(inb),
              "被引用的形式": sorted({e["form"] for e in inb}),
              "本索引不覆盖的形式": ["别名/口语指代", "反引号内的相对路径（若 basename 不匹配）",
                                     "被排除目录内的引用", ">%.0fMB 文件的正文" % meta.get("coverage", {}).get("content_size_cap_mb", 0)]})
    return 0


def cmd_stats(args):
    idx = load_index(args, need_edges=True)
    if not idx:
        return 2
    man, edges, meta = idx
    indeg = {}
    for e in edges:
        indeg[e["to"]] = indeg.get(e["to"], 0) + 1
    top = sorted(indeg.items(), key=lambda kv: -kv[1])[:25]

    # ★ 2026-09-27 加：歧义报告。原先这件事要靠调用方写一段 `python -c` 去 json 里数 ✗✓
    #   而错题库 12-工具.md:1402 明令「禁止使用 python -c，任何 Python 先 write 成 .py」
    #   ⇒ 正确做法是把这类「每次都要现写的小分析」下沉成工具自己的子命令 ✓
    bucket = {"1": 0, "2": 0, "3-5": 0, "6+": 0}
    tok_edges = {}
    tok_files = {}
    for e in edges:
        c = e.get("candidates", 1)
        # ★ 分桶边界 2 / 5 的依据（2026-09-27 补）：只为**一眼区分严重程度**，
        #   不是精确阈值 —— 实测 A 工作区分布 {1:36188, 2:4676, 3-5:3055, 6+:4531}，
        #   用 2 与 5 两个边界正好把「唯一 / 略歧义 / 中度 / 重度」分开 ✓
        bucket["1" if c == 1 else ("2" if c == 2 else ("3-5" if c <= 5 else "6+"))] += 1
        if c > 1:
            tok_edges[e["token"]] = tok_edges.get(e["token"], 0) + 1
            tok_files.setdefault(e["token"], set()).add(e["to"])
    worst = sorted(tok_edges.items(), key=lambda kv: -kv[1])[:15]

    emit(cover(meta, "stats", ["manifest", "edges"], len(man), {}, man=man))
    storage = meta.index_dir.database.name if is_sqlite_index(meta.index_dir) else None
    emit({"rec": "row", "artifact": storage or "manifest.jsonl", "records": len(man),
          **({"table": "files"} if storage else {}),
          "ext_histogram": meta.get("coverage", {}).get("ext_histogram")})
    emit({"rec": "row", "artifact": storage or "edges.jsonl", "records": len(edges),
          **({"table": "edges"} if storage else {}),
          "ambiguous_edges": meta.get("ambiguous_edges"),
          "content_scanned": meta.get("content_scanned"),
          "build_seconds": meta.get("build_seconds")})
    emit({"rec": "row", "ambiguity_buckets": bucket,
          "means": "candidates 只统计匹配文件数。包属性仍可能与子模块同名。只查已确认关系用 --state verified。"})

    # ★ 四态计数（判据 §2 ③-d：四态之和必须精确等于边总数）✓
    vs = meta.get("verification_states") or {}
    if vs:
        ssum = sum(vs.values())
        emit({"rec": "row", "verification_states": vs,
              "sum": ssum, "edges": len(edges),
              "sum_equals_total": ssum == len(edges),
              "def": meta.get("verification_state_def"),
              "means": "★ verified = 唯一候选且最近（可直接采信）；candidate = 目标不唯一或距离远。"
                       "★ 用 refs/chain --state verified 只取可信边"})

    # ★ 2026-09-27 加：内容重复簇。实测本工作区 7.0% 的文件是冗余副本，
    #   最大一簇 144 份完全相同 ⇒ 这既是消歧的关键信息，也是对工作区本身的发现 ✓
    bysha = {}
    for r in man:
        if r.get("sha1"):
            bysha.setdefault(r["sha1"], []).append(r["path"])
    clusters = sorted((v for v in bysha.values() if len(v) > 1), key=lambda v: -len(v))
    redundant = sum(len(v) - 1 for v in clusters)
    hashed = sum(1 for r in man if r.get("sha1"))
    emit({"rec": "row", "content_duplicate_clusters": len(clusters),
          "redundant_copies": redundant,
          "files_hashed": hashed,
          "means": "★ 这些文件的【内容完全相同】（sha1 相同）⇒ 在消歧时它们其实是同一个逻辑节点。"
                   "★ 只覆盖 ≤%.0fMB 的文本文件（口径见 coverage）" % HEAD_CAP_MB})
    for v in clusters[:10]:
        emit({"rec": "row", "duplicate_cluster": len(v), "sample": v[0], "copies": v[:6]})
    for t, n in worst:
        emit({"rec": "row", "polluting_token": t, "edges": n,
              "same_name_files": len(tok_files[t])})
    for p, n in top:
        emit({"rec": "row", "top_referenced": p, "referenced_by": n})
    return 0


def cmd_stale(args):
    """★ 确定性的陈旧判定：全量重扫并逐条对拍（比查询里那个"有界探针"强）。

    ★ 为什么两个都要（P4 判据 §4）：
      · 查询里的探针**必须有界**（⑤-d 要求 <20ms）⇒ 只能说「未检出变化」，
        那句"未检出"**不等于**"新鲜" ✓
      · 本命令是**显式调用**的，可以慢（实测全盘 walk 8.2 s / 165201 文件）⇒
        给出**确定**答案：变了几个、丢了几个、多了几个 ✓
      ★ 分职能是刻意的：**便宜的探针负责"报警"，贵的命令负责"确诊"** ✓
    """
    from wsidx_core.panels import indexed_boundaries, panel_boundaries, within

    root = os.path.abspath(args.root)
    idx = load_index(args, need_edges=False)
    if not idx:
        return 2
    man, _, meta = idx
    base_epoch = meta.get("built_at_epoch")

    boundaries = panel_boundaries(root)
    old_boundaries = indexed_boundaries(meta)
    scope_changed = boundaries != old_boundaries
    if scope_changed and boundaries:
        man = [row for row in man if not any(within(row["path"], path) for path in boundaries)]
    walk_diagnostics = {}
    files, _, _, _, _ = walk(root, load_ignore(root), diagnostics=walk_diagnostics,
                              panel_boundaries=boundaries)
    changes = workspace_changes(root, man, files)
    changed, missing, new, unknown = (changes[k] for k in ("changed", "missing", "new", "unknown"))

    enumeration_errors = walk_diagnostics.get("enumeration_errors", [])
    stale = bool(scope_changed or changed or missing or new)
    state = "stale" if stale else ("unknown" if unknown or enumeration_errors else "consistent")
    complete = state != "unknown" and not unknown and not enumeration_errors
    emit({"rec": "meta", "cmd": "stale", "root": root,
          "generation": meta.get("generation"), "built_at": meta.get("built_at"),
          "index_age_seconds": (int(time.time()) - base_epoch) if isinstance(base_epoch, int) else None,
          "checked": len(man), "changed": len(changed),
          "missing": len(missing), "new": len(new), "unknown": len(unknown),
          "enumeration_errors": {"count": len(enumeration_errors),
                                 "samples": enumeration_errors[:20]},
          "scan_complete": complete,
          **({"panel_scope_changed": scope_changed} if boundaries or old_boundaries else {}),
          "state": state,
          "stale": (True if stale else (False if state == "consistent" else None)),
          "verdict": ("★ **确定陈旧**" if stale else
                      "★ **证据不足，状态未知**：存在未能核验的文件或扫描错误" if state == "unknown" else
                      "★ **确定一致**：清单内文件状态/指纹已核验，且无新增文件"),
          "notice": ("★ STALE_INDEX：工作区与索引不一致 ⇒ `refs`/`chain`/`find` 的结果**不得**当最新事实用；"
                     "请重跑 build ✗✓" if stale else
                     "★ 本次有状态未知项，不能把结果当「确定一致」；详情见 unknown / enumeration_errors ✗✓"
                     if state == "unknown" else None)})
    for p in changed[:20]:
        emit({"rec": "row", "kind": "changed", "path": p})
    for p in missing[:20]:
        emit({"rec": "row", "kind": "missing", "path": p})
    for p in unknown[:20]:
        emit({"rec": "row", "kind": "unknown", "path": p,
              "why": "没有足够的基线证据核验内容是否变化"})
    for p in new[:20]:
        emit({"rec": "row", "kind": "new", "path": p})
    return 0
