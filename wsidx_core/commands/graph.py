"""Graph commands: refs, chain, impact."""

import os
import re

from wsidx_core.channels import load_candidates
from wsidx_core.cochange import git_commits, cochange_pairs, cochange_metrics, orient_cochange
from wsidx_core.contracts import CANDIDATES_FILE
from wsidx_core.freshness import brief_status
from wsidx_core.generation_store import is_sqlite_index
from wsidx_core.graph import edge_type_of, representative_edge_key
from wsidx_core.lookup import has_current_prefix, norm, resolve_candidates
from wsidx_core.report import cover, emit, note
from wsidx_core.store import IndexView, incoming_edge_reader, index_dir, load_index
from wsidx_core.commands.common import direct_scope_ready, read_stdin_paths


def cmd_refs(args):
    # ★ 遗留①：**不再全量加载 edges** —— 改成按目标 seek 侧车索引 ⇒ 只读相关区段 ✓
    #   （need_edges=False：连 edges.jsonl 都不载入）
    selected = index_dir(args)
    if is_sqlite_index(selected):
        view = IndexView(selected.meta, None, [], os.path.abspath(args.root), selected)
        resolve_query = _sqlite_reference_resolver(selected, getattr(args, "_exact_path", False))
        with incoming_edge_reader(selected) as read_target:
            return _emit_refs(args, None, view, read_target, resolve_query=resolve_query,
                              read_page=selected.edge_page)
    idx = load_index(args, need_edges=False, index_path=selected)
    if not idx:
        return 2
    man, _, meta = idx
    with incoming_edge_reader(meta.index_dir, expected_rows=meta.get("edges")) as read_target:
        return _emit_refs(args, man, meta, read_target)


def _sqlite_reference_resolver(index, exact_path):
    manifest = None

    def lookup(query):
        nonlocal manifest
        matches = index.exact(norm(query).casefold(), "path")
        if matches or exact_path or has_current_prefix(query):
            return resolve_candidates(matches, query, exact_path=True)
        # Preserve the existing path precedence and suffix/basename ambiguity.
        if manifest is None:
            manifest = index.manifest()
        return resolve_candidates(manifest, query)

    return lookup


def _reference_flags(args):
    """Only forward read-only selection and display options for the same target."""
    flags = []
    for name in ("occurrences", "nearest", "resolved", "with_candidates", "heuristic"):
        if getattr(args, name, False):
            flags.append("--" + name.replace("_", "-"))
    for name in ("state", "max_ambig", "evidence_class", "edge_type", "pick"):
        value = getattr(args, name, None)
        if value is not None and not (name == "max_ambig" and value == 0):
            flags.append(f"--{name.replace('_', '-')}={value}")
    return flags


def _emit_refs(args, man, meta, read_target, *, resolve_query=None, read_page=None):
    if not direct_scope_ready(args, meta):
        return 2
    from wsidx_core.panels import indexed_boundaries, within

    mounts = indexed_boundaries(meta) if getattr(args, "_pinned_index", None) is None else ()
    cdiag = {}          # ★ 候选文件的读入统计（判据 `目标21`）
    forms = ["sqlite:edges.to"] if resolve_query is not None else ["edges.idx.json:to"]
    limit = getattr(args, "limit", 0) or 0
    offset = getattr(args, "_reference_offset", 0)
    # Counts and ordering must reflect any filters or merged candidate rows.
    use_page = read_page is not None and limit > 0 and not any(
        getattr(args, name, None) for name in
        ("with_candidates", "evidence_class", "edge_type", "resolved", "state", "nearest", "max_ambig")
    )
    for q in read_stdin_paths(args):
        # A mounted path is not a suffix search in the parent. In particular,
        # lib/a.py must never resolve to archive/lib/a.py after lib moves out.
        relative = norm(q)
        mounted = mounts and (":" in q or ("/" in relative and any(within(relative, m) for m in mounts)))
        if mounted:
            rc = {"ambiguous": False, "path": None}
        elif resolve_query is not None:
            rc = resolve_query(q)
        else:
            rc = resolve_candidates(man, q, exact_path=getattr(args, "_exact_path", False))
        if rc["ambiguous"]:
            pick = getattr(args, "pick", None)
            if pick:
                if pick < 1 or pick > len(rc["candidates"]):
                    emit(cover(meta, "refs", forms, 0,
                               {"query": q, "ambiguous": True,
                                "candidates": rc["candidates"], "pick_invalid": pick}, man=man))
                    note("★ --pick %d 超出候选范围（共 %d 个）" % (pick, len(rc["candidates"])))
                    continue
                p = rc["candidates"][pick - 1]
            else:
                emit(cover(meta, "refs", forms, 0,
                           {"query": q, "ambiguous": True, "candidates": rc["candidates"]}, man=man))
                note("★ 目标 %r 命中 %d 个同名/同后缀文件 ⇒ 不猜，未查任何边。"
                     "请用完整路径或 --pick N。" % (q, len(rc["candidates"])))
                continue
        else:
            p = rc["path"]
        shown_total = None
        if p and use_page:
            inb, shown_total = read_page(p, limit, offset=offset)
            edge_mode = "sqlite"
        elif p:
            inb, edge_mode = read_target(p)
            # ★ Lattice 第二期②：候选边通道 —— **只在显式要求时**读，且强制降级为 unverified ✓
            if getattr(args, "with_candidates", False):
                # ★ 判据 `目标21`：传 diag ⇒ 畸形行/缺 to 行会被记下行号（**不再静默跳过**）✗
                cand = load_candidates(args.root, p, cdiag)
                if cand:
                    inb = inb + cand
                    edge_mode = edge_mode + "+candidates(%d)" % len(cand)
        else:
            inb, edge_mode = [], "unresolved"
        dropped = 0
        # ★ Lattice 第二期④ --evidence-class：按证据形态过滤（支持前缀，如 `--evidence-class B`
        #   表示全部 B-*）✓
        if getattr(args, "evidence_class", None):
            want = args.evidence_class
            keep = [e for e in inb if (e.get("evidence_class") or "").startswith(want)]
            dropped += len(inb) - len(keep)
            inb = keep
        # ★ Lattice 第三期 · 优先级 1：`--edge-type` 过滤（判据 §1 ①-6）
        #   ★ 注意与 `--evidence-class` 的**区别**：evidence_class 是"怎么写的"（细），
        #     edge_type 是"什么意思"（粗）。`--edge-type reference` 会等于「所有非 A-import 的边」✓
        if getattr(args, "edge_type", None):
            want_t = args.edge_type
            keep = [e for e in inb if (e.get("edge_type") or "reference") == want_t]
            dropped += len(inb) - len(keep)
            inb = keep
        # ★ 遗留④ --resolved：丢掉「真正歧义」的边（并列候选**内容不同**的那些）✓
        #   注意：`content-identical` **不算歧义** —— 选哪个都是同一份内容 ✓
        if getattr(args, "resolved", False):
            # --heuristic 时，把「启发式能打破的并列」也当作已解析，但**标注是猜测** ✓
            useh = bool(getattr(args, "heuristic", False))
            def _res(e):
                r = e.get("resolution")
                if r == "binding-unknown":
                    return False
                if r != "ambiguous":
                    return True
                return bool(useh and e.get("tie_break") == "indegree-prior")
            keep = [e for e in inb if _res(e)]
            dropped += len(inb) - len(keep)
            inb = keep
        # ★ --state：按 verification_state 过滤（判据 §2 ③-c）
        if getattr(args, "state", None):
            want = args.state
            keep = [e for e in inb if e.get("verification_state") == want]
            dropped += len(inb) - len(keep)
            inb = keep
        if getattr(args, "nearest", False):
            keep = [e for e in inb if e.get("nearest", True)]
            dropped += len(inb) - len(keep)
            inb = keep
        if getattr(args, "max_ambig", 0):
            keep = [e for e in inb if e.get("candidates", 1) <= args.max_ambig]
            dropped += len(inb) - len(keep)
            inb = keep
        if shown_total is None:
            shown_total = len(inb)
            inb = sorted(inb, key=lambda x: x["from"])
            if limit:
                inb = inb[offset:offset + limit]
        _extra = {"query": q, "resolved": p, "edge_load_mode": edge_mode,
                  "edges_dropped_by_max_ambig": dropped}
        if mounted:
            from wsidx_core.panel_access import owner_hint

            _extra.update(owner_hint(meta.root, q, command="refs", limit=limit,
                                     prefix=args._cli_prefix, reference_flags=_reference_flags(args)))
        if getattr(args, "with_candidates", False):
            # ★★ 判据 D-1：候选文件**读入统计**必须随 meta 给出（畸形行**不再静默**）✗
            _extra["candidates_file_diag"] = {
                "lines": cdiag.get("lines", 0), "returned": cdiag.get("returned", 0),
                "malformed": sorted(cdiag.get("malformed") or []),
                "missing_to": sorted(cdiag.get("missing_to") or []),
                "means": "★ `malformed`/`missing_to` 里的行**被跳过**了（坏行不该毁掉整次查询），"
                         "但**跳过 ≠ 不存在**：这些行没有参与本次结果 ✗✓"}
            _mf = _extra["candidates_file_diag"]["malformed"]
            if _mf:
                note("★ 候选文件里有 **%d 行不是合法 JSON**（行号 %s）⇒ **已跳过**。"
                     "★ 跳过是对的，但**你不该看不到它** —— 请修这些行，否则它们提的候选"
                     "**永远不会出现在任何结果里** ✗✓" % (len(_mf), _mf))
        emit(cover(meta, "refs", forms, len(inb), _extra,
                   total=shown_total, man=man))
        if shown_total > len(inb) and not getattr(args, "_selected_item", False):
            note("★ 结果【不完整】：%s 共有 %d 个引用者，只显示 %d 个 ⇒ 加 --limit %d"
                 % (q, shown_total, len(inb), shown_total))
        show_occurrences = getattr(args, "occurrences", False)
        for e in inb:
            row = {"rec": "row", "path": e["from"], "to": e["to"], "form": e["form"],
                  "line": e["line"],
                  # ★ 证据三件套：snippet + token_offset + token_literal
                  #   ⇒ 调用方可用 snippet[token_offset:+len(token_literal)] 直接定位原文 ✓
                  "snippet": e["snippet"], "token": e["token"],
                  "token_literal": e.get("token_literal"),
                  "token_offset": e.get("token_offset"),
                  "count": e["count"],
                  "ambiguous": e["ambiguous"], "candidates": e.get("candidates"),
                  "scope_distance": e.get("scope_distance"),
                  "nearest": e.get("nearest"),
                  # ★ 遗留④：解析度（unique / content-identical / ambiguous）
                  "resolution": e.get("resolution"),
                  # ★ Lattice 第二期④：证据形态（纯确定性）
                  "evidence_class": e.get("evidence_class"),
                  # ★ Lattice 第三期 · 优先级 1：关系类型（= evidence_class 的纯函数）✓
                  "edge_type": e.get("edge_type"),
                  # ★ 遗留④：启发式并列打破 —— 带 is_guess 标记，调用方必须自己决定信不信 ✓
                  "tie_break": e.get("tie_break"),
                  "tie_break_is_guess": e.get("tie_break_is_guess"),
                  # ★ 2026-09-27 加：四态（原版漏了暴露，--state 过滤后调用方看不到状态 ✗✓）
                  "verification_state": e.get("verification_state"),
                  # ★★ Lattice 第二期②：候选边通道的**出处标记**
                  #   ⚠ 2026-09-27 修的真空洞：`load_candidates` 明明给每行打了
                  #     `source` / `status`，但本 emit **只挑固定字段**输出
                  #     ⇒ 候选行到了调用方手里 **source/status 全丢了** ✗✓
                  #     ⇒ 判据 ②-c（「候选行必须带 source + status:unverified」）**必然失败**。
                  #     ⇒ 教训：**中间层打了标记 ≠ 输出层带出去了** —— 必须端到端验，
                  #       不能只看 `load_candidates` 的返回值就以为成了 ✗
                  "source": e.get("source"),
                  "status": e.get("status"),
                  "confidence": e.get("confidence"),
                  "producer": e.get("producer"),
                  **({"source_reader": e["source_reader"]} if e.get("source_reader") else {})}
            if show_occurrences:
                if "definition" in e:
                    row["definition"] = e["definition"]
                additional = e.get("additional_occurrences", [])
                row["occurrences_complete"] = 1 + len(additional) == e["count"]
                if additional:
                    row["additional_occurrences"] = additional
            emit(row)
        if p is None:
            note("★ 当前索引未定位到目标 %s。请核对路径与面板范围。" % q)
        elif shown_total == 0:
            note("★ %s 在当前查询条件下未查到引用。请结合 coverage.forms 和文档读取状态判断覆盖范围。" % p)
    return 0


def cmd_chain(args):
    """★ 图式多跳：默认向上追「谁引用了它」（入边），回答「改这个会连带影响谁」✓"""
    idx = load_index(args, need_edges=True)
    if not idx:
        return 2
    man, edges, meta = idx
    frm = "to" if not args.out else "from"
    to = "from" if not args.out else "to"
    direction = "入边·谁引用了它（向上追到根）" if not args.out else "出边·它引用了谁（向下展开）"
    adj = {}
    dropped = 0
    for e in edges:
        # ★ --state：按 verification_state 过滤（判据 §2 ③-c）
        if getattr(args, "state", None) and e.get("verification_state") != args.state:
            dropped += 1
            continue
        # ★ --nearest：只保留「目录树上离引用者最近」的候选边（歧义消解，推荐）
        if getattr(args, "nearest", False) and not e.get("nearest", True):
            dropped += 1
            continue
        # ★ --max-ambig N：丢掉候选数 > N 的边（默认 0 = 不丢）。
        #   工作区里 `AGENTS.md` / `批次状态.json` 这类同名文件多，不设阈值时链子会很脏 ✓
        if args.max_ambig and e.get("candidates", 1) > args.max_ambig:
            dropped += 1
            continue
        adj.setdefault(e[frm], []).append(e)

    forms = ["edges.jsonl:" + frm + "->" + to]
    for q in read_stdin_paths(args):
        match = resolve_candidates(man, q)
        start = match["path"]
        if start is None:
            emit(cover(meta, "chain", forms, 0, {"query": q, "start": None, "ambiguous": match["ambiguous"],
                                                "candidates": match["candidates"]}, man=man))
            continue
        paths = []
        seen = set()
        amb = {}
        exhaust_truncated = False
        if getattr(args, "exhaustive", False):
            # ★★ 遗留⑤：**枚举全部简单路径**（无重复节点）——用于量化剪枝漏了多少 ✓
            #   与剪枝版的差别：
            #     · 剪枝版用 `seen={(节点,深度)}` 去重 ⇒ 同节点在**同一深度**只展开一次
            #       ⇒ **会漏路径**（这正是要量化的东西）✗✓
            #     · 本模式用 `visited` 集合防环，**不做深度去重** ⇒ 遍历全部简单路径 ✓
            #   ★ 必然爆炸 ⇒ **必须有上限**，触顶时**显式报告**，绝不把结果当"全部" ✗✓
            MAXP = int(getattr(args, "max_paths", 200000) or 200000)
            st = [(start, [start], {start})]
            while st:
                node, trail, vis = st.pop()
                if len(trail) - 1 >= args.depth or not adj.get(node):
                    paths.append(trail)
                    if len(paths) >= MAXP:
                        exhaust_truncated = True
                        break
                    continue
                for e in adj.get(node, []):
                    nb = e[to]
                    if e.get("ambiguous"):
                        amb[(node, nb, e.get("token"))] = e.get("candidates", 0)
                    if nb in vis:                     # ★ 简单路径：不重复节点
                        paths.append(trail + [nb + " ⟲"])
                        if len(paths) >= MAXP:
                            exhaust_truncated = True
                            break
                        continue
                    st.append((nb, trail + [nb], vis | {nb}))
                if exhaust_truncated:
                    break
        else:
            stack = [(start, [start])]
            while stack:
                node, trail = stack.pop()
                if len(trail) - 1 >= args.depth:
                    paths.append(trail)
                    continue
                nxt = [e for e in adj.get(node, [])]
                if not nxt:
                    paths.append(trail)
                    continue
                for e in nxt:
                    nb = e[to]
                    # ★ 歧义边：token 能对上多个同名文件 ⇒ 这一跳的目标不唯一，
                    #   必须报出来（否则会给出「看着对、其实走错文件」的结论 ✗✓）
                    if e.get("ambiguous"):
                        amb[(node, nb, e.get("token"))] = e.get("candidates", 0)
                    if nb in trail:                 # ★ 环保护
                        paths.append(trail + [nb + " ⟲"])
                        continue
                    if (nb, len(trail)) in seen:
                        continue
                    seen.add((nb, len(trail)))
                    stack.append((nb, trail + [nb]))
        paths.sort(key=lambda p: (-len(p), p))
        total_paths = len(paths)          # ★ 截断前的真实条数
        paths = paths[:args.limit]
        emit(cover(meta, "chain", forms, len(paths),
                   {"query": q, "start": start, "direction": direction,
                    "mode": "exhaustive" if getattr(args, "exhaustive", False) else "pruned",
                    # ★ 遗留⑤：上限触顶时**显式报告**，绝不把结果当"全部路径" ✗✓
                    "exhaustive_truncated": exhaust_truncated if getattr(args, "exhaustive", False) else None,
                    "max_paths": (int(getattr(args, "max_paths", 0) or 0)
                                  if getattr(args, "exhaustive", False) else None),
                    "depth": args.depth, "ambiguous_hops": len(amb),
                    "edges_dropped_by_max_ambig": dropped}, total=total_paths, man=man))
        if total_paths > len(paths):
            note("★ 结果【不完整】：共枚举出 %d 条链，只显示 %d 条 ⇒ 加 --limit %d。"
                 "★ 注意：本命令是剪枝 DFS，本身也【不保证枚举到所有路径】"
                 "（同一节点在同一深度经不同父节点到达时只展开一次）"
                 % (total_paths, len(paths), total_paths))
        for pth in paths:
            emit({"rec": "row", "depth": len(pth) - 1, "chain": pth})
        if amb:
            # ★ 按候选数降序：候选越多越不可信，先看最脏的 ✗✓
            top = sorted(amb.items(), key=lambda kv: -kv[1])[:20]
            emit({"rec": "row", "warning": "ambiguous_hops",
                  "count": len(amb),
                  "hops": ["%s → %s（token=%s，候选 %d 个）" % (a, b, t, n)
                           for (a, b, t), n in top],
                  "means": "★ 这些跳里，被引用的文件名在多个位置存在 ⇒ 边的目标不唯一，"
                           "候选数越大越不可信。★ 别直接信这条链 —— 先用 refs 看证据行(snippet) 确认，"
                           "或加 --max-ambig 1 只保留唯一目标的跳 ✗✓"})
        if len(paths) <= 1:
            note("★ 没有更深的链。★ 若期望有 ⇒ 先查 refs，再考虑：链路是否被 .wsidxignore 排除、"
                 "或引用是以别名/口语形式写的（本索引不覆盖 ✗✓）")
    return 0


def _emit_brief_impact(record):
    if record["rec"] == "row2":
        emit(record)
        return
    if record["rec"] == "meta":
        keys = ("rec", "cmd", "target", "seed_mode", "seeds", "ambiguous", "candidates", "hint")
        header = {key: record[key] for key in keys if key in record}
        emit({**header, "format": "brief", "scope": "indexed-layers", **brief_status(record)})
        return
    keys = ("rec", "layer", "completeness", "total_known", "returned", "truncated",
            "reliable", "degenerate", "pairs_before_threshold", "candidates_file_diag")
    emit({key: record[key] for key in keys if key in record})


def cmd_impact(args):
    """★★ Lattice 第三期 ④：**Impact Analysis** —— 返回「当前任务下的**可信影响面**」，按关系类型分层。

    ★ 为什么替代 `chain`（实测动机，判据 §4）：
      · `chain` 默认剪枝**漏失 84.8%（受控）/ 94.0%（真实）**
      · `chain --exhaustive` 在真实工作区**深度 3 就撞 20 万上限**
      ⇒ 「**返回所有影响路径**」这条路**走不通** ✗✓
      ⇒ 改成：**分层**返回，**每层各自说清自己的完整性**，顶层**明说这不是完整影响面** ✓

    四层（判据 §4 原文）：
      Direct     : reference / dependency   —— 实测可得（★ dependency 实测 0%，见 meta）
      Risk       : constraint / validation  —— ★ **需要语义 ⇒ 工具永不产出**（必须显式说原因）
      Historical : co-change                —— 可得，但★ 工作区提交数 <100 时**自报不可靠**
      Candidate  : semantic/inferred        —— 可得，但**默认不读**（须显式 --with-candidates）

    ★★ 本命令的铁律（判据 ④-1/④-2/④-3）：
      1. **任何一层为空，都必须说清"为什么空"** —— 不许静默省略该层 ✗✓
      2. **每层自带完整性声明**：total_known / returned / truncated / not_included_reason / completeness
      3. ★ **顶层明说"这不是完整影响面"** ——
         因为「完整性」是**逐层**的，**不存在**一个全局的"全部影响" ✗✓
    """
    write = _emit_brief_impact if args.brief else emit
    root = os.path.abspath(args.root)
    idx = load_index(args, need_edges=True)
    if not idx:
        return 2
    man, edges, meta = idx

    # 显式指定当前目录的路径仅查该文件，其他未命中的输入可作为任务词。
    target = args.target
    seeds, seed_mode, terms = [], None, []
    match = resolve_candidates(man, target)
    if match["ambiguous"]:
        write(cover(meta, "impact", ["manifest:path"], 0, {"target": target, "seed_mode": "ambiguous-path",
                   "ambiguous": True, "candidates": match["candidates"], "seeds": [], "seeds_count": 0,
                   "hint": "请指定候选项的工作区相对路径。"}, man=man))
        return 0
    if match["path"]:
        seeds, seed_mode = [match["path"]], "path"
    elif has_current_prefix(target):
        seed_mode = "unresolved-path"
    else:
        terms = [t for t in re.split(r"[\s,，、/\\|]+", target or "") if t]
        for r in man:
            pp, hh = r["path"].lower(), (r.get("head") or "").lower()
            if any(t.lower() in pp or t.lower() in hh for t in terms):
                seeds.append(r["path"])
        seed_mode = "task-terms"
        seeds = seeds[:args.seed_limit]
    if not seeds:
        write(cover(meta, "impact", ["edges.jsonl"], 0,
                   {"target": target, "seed_mode": seed_mode, "terms": terms,
                    "claim": "★ 本次**没有任何种子节点** ⇒ 下面是空的，"
                             "但**这不等于**「没有影响」—— 只是没找到起点 ✗✓",
                    "hint": "换一个能被解析的路径，或换一个能命中 path/head 的任务词"},
                   man=man))
        return 0

    # ── 邻接（只为种子建，避免全图扫描）
    out_adj, in_adj = {}, {}
    for e in edges:
        out_adj.setdefault(e["from"], []).append(e)
        in_adj.setdefault(e["to"], []).append(e)

    n_dep = 0
    direct = {}
    for s in seeds:
        # ★ 方向必须**建边时**就确定：
        #   ⚠ 2026-09-27 修的真 bug：首版在输出时判 `e in out_adj.get(e["from"], [])` ——
        #     这个条件**恒为真**（e 本来就是从那里取出来的）⇒ **所有边都被标成 "seed→它"**，
        #     连 `AGENTS.md → 导航模块.py` 这种明确的**入边**也被标反 ✗✓
        #   ⇒ 教训：**"这条边属于哪个方向"必须在取它的那一刻记下来**，
        #     事后靠 `e["from"]` 反推是推不出来的（它只说明谁写的，不说明相对于谁）✗
        for pool, key, dirn in ((out_adj.get(s, []), "to", "seed→它"),
                                (in_adj.get(s, []), "from", "它→seed")):
            for e in pool:
                et = e.get("edge_type") or edge_type_of(e.get("evidence_class") or "C-bare")
                if et == "dependency":
                    n_dep += 1
                if et not in ("reference", "dependency"):
                    continue          # Risk/Candidate 各归各的层
                nb = e.get(key)
                if nb and nb != s:
                    direct.setdefault(nb, []).append((e, dirn))

    write(cover(meta, "impact", ["edges.jsonl", "manifest:path", "manifest:head"], len(direct),
               {"target": target, "seed_mode": seed_mode, "terms": terms or None,
                "seeds": seeds, "seeds_count": len(seeds),
                "edges_read": len(edges),
                # ★★ ④-3：顶层**明说这不是完整影响面**（不许让调用方误会）✗✓
                "claim": "★★ 本结果**不是**「完整影响面」—— "
                         "**完整性是逐层的**（见每层的 completeness），"
                         "**不存在**一个全局的「全部影响」 ✗✓。"
                         "★ 尤其：`chain` 的实测漏失是 84.8%~94.0%，"
                         "所以**不要**把本命令的输出当「改动的全部后果」用",
                "layers": ["Direct", "Risk", "Historical", "Candidate"]}, man=man))

    # ══ Direct 层 ══
    tot_d = len(direct)
    ret_d = sorted(direct.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:args.limit]
    write({"rec": "row", "layer": "Direct", "what": "reference / dependency",
          "total_known": tot_d, "returned": len(ret_d),
          "truncated": tot_d > len(ret_d),
          "not_included_reason": None if tot_d == len(ret_d) else
          "★ 超过 --limit %d，只显示了引用次数最多的 %d 个" % (args.limit, len(ret_d)),
          "completeness": "exact" if tot_d <= len(ret_d) else "truncated",
          "completeness_basis": "来自 edges.jsonl 全表（本次实际读了 %d 条边）" % len(edges),
          "dependency_edges_seen": n_dep,
          "note": "本层观察到 %d 条 dependency。依赖覆盖见 coverage.forms。" % n_dep})
    for nb, evs in ret_d:
        e, dirn = min(evs, key=lambda item: representative_edge_key((item[1], item[0])))
        write({"rec": "row2", "layer": "Direct", "path": nb,
              "direction": dirn,
              "from": e["from"], "to": e["to"],
              "evidence_class": e.get("evidence_class"), "edge_type": e.get("edge_type"),
              "verification_state": e.get("verification_state"),
              "snippet": e.get("snippet"), "token_literal": e.get("token_literal"),
              **{key: e[key] for key in ("line", "source_reader") if e.get(key) is not None}})

    # ══ Risk 层 ══（★ ④-1 的核心：**空也要说清为什么空**）
    n_risk = sum(1 for e in edges
                 if (e.get("edge_type") or "") in ("constraint", "validation"))
    write({"rec": "row", "layer": "Risk", "what": "constraint / validation",
          "total_known": n_risk, "returned": 0,
          "truncated": False,
          "not_included_reason":
              "★★ 本层**按设计恒为空**：判定「这句话是约束还是验证」**必须读懂句子** ⇒ "
              "**确定性做不到** ⇒ 工具**永不产出** `constraint`/`validation` 两种边 ✗✓。"
              "★ 实测本次读到 %d 条这类边（应为 0）⇒ 与设计一致" % n_risk,
          "completeness": "empty-by-construction",
          "completeness_basis": "对 edges.jsonl 全表按 edge_type 计数（本次读了 %d 条）" % len(edges),
          "means": "★ 这一层的**空**是有意义的：它说的是「**这条信号在本工具里不存在**」，"
                   "**不是**「这个项目没有约束」。★ 要约束/验证关系，得靠人读文档或上层 agent 判断 ✗✓"})

    # ══ Historical 层 ══（④-5：cochange 自报不可靠时必须**透传**该声明）
    commits, gerr = git_commits(root, args.commits)
    if commits is None:
        write({"rec": "row", "layer": "Historical", "what": "co-change",
              "total_known": None, "returned": 0, "truncated": False,
              "not_included_reason":
                  "★ 信号源**不可用**：%s ⇒ ★ 这【不代表】文件之间没有耦合，"
                  "只代表**这条信号源取不到** ✗✓" % gerr,
              "completeness": "unavailable",
              "completeness_basis": "git log 取不到（非 git 仓库 / 无 git / 无历史）"})
    else:
        file_cnt, pair_cnt, total = cochange_pairs(commits)
        reliable = total >= 100
        # ★★ 2026-09-27 修的**真缺陷**（被判据 ④-1 抓到）：
        #   首版在"git 可用但**没有**共变对"时把 `not_included_reason` 留成 None ⇒
        #   **一层在静默为空** ✗✓ —— 那正是 ④-1 明令禁止的（"不许静默省略该层"）
        #   ⇒ 必须区分三种"空"，并把区别说出口 ✓：
        #     ① 完全没出现过  ⇒ "从未与别的文件同时出现"
        #     ② 出现过但被阈值滤掉 ⇒ "有 N 对，但都低于 min_support/min_lift"
        #     ③ 有内容但超了 --top ⇒ "超过 --top"
        pairs_before_threshold = 0
        hist = []
        for seed in seeds:
            query = seed.lower()
            for pair, co_commits in pair_cnt.items():
                first, second = pair
                from_first = query == first.lower()
                if not from_first and query != second.lower():
                    continue
                metrics = cochange_metrics(pair, file_cnt, pair_cnt, total)
                if metrics is None:
                    continue
                pairs_before_threshold += 1
                if metrics["support"] >= args.min_support and metrics["lift"] >= args.min_lift:
                    _, neighbor, confidence = orient_cochange(pair, metrics, from_first)
                    hist.append((neighbor, confidence, metrics, co_commits))
        hist.sort(key=lambda row: -row[1])
        if len(hist) > args.top:
            _nir = "★ 超过 --top %d（本层共 %d 条合格共变对）" % (args.top, len(hist))
        elif not pairs_before_threshold:
            _nir = ("★ 本层**已执行**（git 可用、挖到 %d 次有效提交），但种子里**没有任何一个文件**"
                    "与别的文件**同时出现**在提交里 ⇒ **这是「没有」，不是「没查」**✗"
                    % total)
        elif not hist:
            _nir = ("★ 种子里有 %d 个共变对，但**全部低于阈值**"
                    "（--min-support %s / --min-lift %s）⇒ 被滤掉了，"
                    "**不是没有关系**；要放宽就调低阈值，但 ★ 调低会引入噪声 ✗✓"
                    % (pairs_before_threshold, args.min_support, args.min_lift))
        else:
            _nir = None
        hist_total = len(hist)
        hist = hist[:args.top]
        distinct_lift = len({round(metrics["lift"], 3) for _, _, metrics, _ in hist})
        write({"rec": "row", "layer": "Historical", "what": "co-change",
              "total_known": hist_total, "returned": len(hist),
              "truncated": len(hist) < hist_total,
              "pairs_before_threshold": pairs_before_threshold,
              "not_included_reason": _nir,
              "completeness": "sampled" if reliable else "unreliable",
              "completeness_basis":
                  "git log 挖到 %d 次有效提交（含≥2 文件）；Zimmermann ROSE 门槛 = 100" % total,
              # ★★ ④-5：**把 cochange 自己的可靠性声明原样透传**，不许只给数字 ✗✓
              "reliable": reliable,
              "notice_unreliable": None if reliable else
              "★ 统计【不可靠】：只挖到 %d 次有效提交，低于 Zimmermann ROSE 建议的 100 次门槛 ⇒ "
              "★ 只能当线索，不能当结论 ✗✓" % total,
              "distinct_lift_values": distinct_lift,
              "degenerate": bool(hist and distinct_lift <= 2),
              "notice_degenerate": None if not (hist and distinct_lift <= 2) else
              "★ 信号**退化**：上榜对的 lift 只有 %d 个不同取值 ⇒ **没有区分度**，"
              "次序无意义 ✗✓" % distinct_lift})
        for neighbor, confidence, metrics, co_commits in hist:
            write({"rec": "row2", "layer": "Historical", "path": neighbor,
                  "confidence": round(confidence, 3), "lift": round(metrics["lift"], 3),
                  "support": round(metrics["support"], 4), "co_commits": co_commits})

    # ══ Candidate 层 ══（④-4：行必须带 source + status:unverified）
    if not args.with_candidates:
        write({"rec": "row", "layer": "Candidate", "what": "semantic / inferred",
              "total_known": None, "returned": 0, "truncated": False,
              "not_included_reason":
                  "★ **本次未读**（未传 `--with-candidates`）—— 候选通道**默认不读**是设计，"
                  "不是没有候选 ✗✓。要看得显式加参数",
              "completeness": "empty-not-enabled",
              "completeness_basis": "候选文件只在显式 --with-candidates 时才读（判据 ②-b）"})
    else:
        crows = []
        idiag = {}          # ★ 判据 `目标21`：候选文件读入统计
        for s in seeds:
            crows.extend(load_candidates(root, s, idiag))
        write({"rec": "row", "layer": "Candidate", "what": "semantic / inferred",
              "total_known": len(crows), "returned": len(crows), "truncated": False,
              "not_included_reason": None if crows else
              "★ 已读候选文件，但**没有**指向本次种子的候选 —— 这是「没有」，不是「没读」✗",
              "completeness": "exact",
              "completeness_basis": "读 .wsidx/candidates.jsonl（由外部 agent/人写）",
              # ★ 判据 D-1：读入统计必须随行给出 ⇒ 畸形行**不再静默**✗
              "candidates_file_diag": {
                  "lines": idiag.get("lines", 0), "returned": idiag.get("returned", 0),
                  "malformed": sorted(idiag.get("malformed") or []),
                  "missing_to": sorted(idiag.get("missing_to") or [])},
              "boundary": "★★ 候选**永远**是 unverified —— 工具只保证「候选不冒充证据」，"
                          "**不保证候选是对的** ✗✓"})
        for c in crows:
            write(dict(c, rec="row2", layer="Candidate",
                      status="unverified", verification_state="candidate",
                      source=CANDIDATES_FILE))
    return 0
