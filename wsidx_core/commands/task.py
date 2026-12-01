"""Task commands: focus and ensure."""

import os
import time
import re

FOCUS_OVERSHOOT_PCT = 5.0

from wsidx_core.build_pipeline import analysis_profile, build_index
from wsidx_core.content_readers import AnalysisModules
from wsidx_core.edge_access import scan_edges
from wsidx_core.execution import execution_for
from wsidx_core.freshness import baseline_integrity, staleness_probe
from wsidx_core.generation_store import current_index_dir
from wsidx_core.graph import representative_edge_key
from wsidx_core.report import cover, emit, note
from wsidx_core.store import load_index


def cmd_focus(args):
    """★ Lattice 第二期①：**任务下钻** —— 「为了完成这个任务，我需要哪些节点？」

    ★ 为什么需要它（实测动机）：
      · `chain` 默认剪枝 **漏失 84.8%（受控）/ 94.0%（真实）** ✗
      · `chain --exhaustive` 在真实工作区**深度 3 就撞 20 万上限** ⇒ **全链路遍历这条路走不通** ✗✓
      ⇒ 改为回答「任务需要哪些节点」而不是「所有影响是谁」✓

    ★ 为什么它**不需要语义**：它是**剪枝/排序**问题 ——
      ① 任务描述 → 在 `path`/`head` 上做**子串命中**（确定性）得到 `core`
      ② 从 core 沿边扩 `--hops` 跳（确定性）
      ③ 按 **`evidence_class` + `verification_state`** 分区（都是已算好的确定性字段）✓
      全程不调模型、不做相似度猜测 ✓

    四个分区（判据 §1 要求分开，不许混成一坨）：
      core        描述直接命中的节点（附命中字段与原因）
      must_check  高证据（B-*/A-*）且 verified 的邻居 —— 改之前应当看
      may_affect  其余邻居（弱证据或歧义）
      not_loaded  明确没纳入的数量（**必须给数**，判据 ①-d）
    """
    root = os.path.abspath(args.root)
    idx = load_index(args, need_edges=False)
    if not idx:
        return 2
    man, _, meta = idx
    terms = [t for t in re.split(r"[\s,，、/\\|]+", args.task or "") if t]
    if not terms:
        emit({"rec": "meta", "cmd": "focus", "ok": False,
              "error": "任务描述为空", "hint": "用法: wsidx focus \"<任务描述>\""})
        return 2

    # ── ① core：确定性子串命中（path 权重 2 / head 权重 1）
    scored = []
    for r in man:
        if args.kind and r["kind"] != args.kind:
            continue
        p, h = r["path"].lower(), (r.get("head") or "").lower()
        sc, why = 0, []
        for t in terms:
            tl = t.lower()
            if tl in p:
                sc += 2
                why.append("path∋%s" % t)
            elif tl in h:
                sc += 1
                why.append("head∋%s" % t)
        if sc:
            scored.append((sc, r["path"], why))
    scored.sort(key=lambda x: (-x[0], x[1]))
    total_core = len(scored)
    scored = scored[:args.limit]
    core = [p for _, p, _ in scored]
    core_set = set(core)

    # ── ② 读全图 + 算度数 + **枢纽抑制**（判据 ①-c 的反例条件逼出来的）
    #   ★ 实测动机（2026-09-27）：hops=2 时子图吞掉 **95.5%** 的全图 ⇒ 触发判据反例条件 ✗✓
    #     真因是**枢纽扩散**：火炬工作区有节点引用 **5322** 个文件
    #     （`_治理…/资产处置清单_v3.json`），一跳就把全图拉进来 ✗
    #   ★ 阈值依据（实测度数分布，不是拍脑袋）：
    #       工作区 A P50=6 P90=29 **P99=118** max=5322
    #       工作区 B P50=7 P90=127 **P99=314** max=943
    #     ⇒ 取**本工作区自己的 P99** 作自适应阈值（两工作区差 2.7 倍，用绝对数必然不合适）✓
    #   ★ 原则：**枢纽本身要报告，但不该当跳板** —— 纳入结果，不从它继续扩 ✓
    index = getattr(meta, "index_dir", None) or meta.get("_index_dir") or current_index_dir(root)
    out_adj, in_adj, deg = {}, {}, {}
    medges = 0
    for e in scan_edges(index):
        a, b = e.get("from"), e.get("to")
        out_adj.setdefault(a, []).append(e)
        in_adj.setdefault(b, []).append(e)
        deg[a] = deg.get(a, 0) + 1
        deg[b] = deg.get(b, 0) + 1
        medges += 1
    if getattr(args, "max_degree", 0):
        hub_thr = args.max_degree
        thr_src = "命令行 --max-degree"
    else:
        dv = sorted(deg.values())
        hub_thr = dv[min(len(dv) - 1, int(len(dv) * 0.99))] if dv else 0
        thr_src = "本工作区度数分布的 P99（自适应）"

    frontier, seen = set(core_set), set(core_set)
    nbr, hub_blocked = {}, set()
    # ★★ 扩跳只走**可信边**（GPT 提案原话：「在可信边界内，找到最有价值的关系子图」）
    #   实测动机：只加枢纽抑制只把子图从 95.5% 压到 **12.36%**，仍不达判据 ①-c 的 5% ✗✓
    #   ⇒ 弱边（C-bare / 非 verified）**进 may_affect 但不传播** ✓
    #   判据依据：`--expand-class` 默认 "B"，即只沿 A-*/B-* 扩；
    #   高证据边实测占 78.4%（工作区 A）/ 89.5%（工作区 B），是主体，不会把图切碎 ✓
    _expand = (args.expand_class or "AB")
    # ★★ 2026-09-27（第 33 轮 · 由目标23 的 Golden Task Set 仪器**第一次跑就撞出来**的真缺陷）：
    #   原文是 `range(max(1, args.hops))` ⇒ `--hops 0` **被静默夹到 1 跳**，
    #   而下面 not_loaded 的文案又按 `args.hops`(=0) 渲染成「不在 core 的 **0** 跳内」✗✓
    #   ⇒ ★ **文案与行为互相矛盾**，且**夹取一声不吭** ——
    #     调用方会以为「没扩张」，实际扩了 1 跳（这就是本项目最忌的"静默地不完整"同族）✗
    #   ★ 修法（**只补"出声 + 口径一致"，绝不改扩张数量**）：
    #     ① 先算**有效跳数** `_hops_eff`；② 夹取时 `note()` 一句；③ 文案一律用有效值 ✓
    _hops_eff = max(1, args.hops)
    if args.hops < 1:
        note("★ `--hops %d` **低于下限 1** ⇒ 本次按 **1 跳**执行"
             "（本工具**没有**「只列 core 不扩张」的模式）。"
             "★ 这是**夹取**不是失败，但按本项目规矩必须出声 —— "
             "否则你会以为它没扩张 ✗✓" % args.hops)
    for _hop in range(_hops_eff):
        nxt = set()
        for node in frontier:
            # ★ 枢纽抑制：不从超阈值节点继续扩（但它已在 seen 里 ⇒ 仍会出现在结果中）✓
            if deg.get(node, 0) > hub_thr:
                hub_blocked.add(node)
                continue
            for pool in (out_adj.get(node, []), in_adj.get(node, [])):
                for e in pool:
                    # ★ 可信边界：弱边不传播 ✓
                    if not str(e.get("evidence_class") or "C-bare").startswith(tuple(_expand)):
                        continue
                    if e.get("verification_state") != "verified":
                        continue
                    nb = e.get("to") if pool is out_adj.get(node, []) else e.get("from")
                    if not nb or nb in seen:
                        continue
                    nxt.add(nb)
                    nbr.setdefault(nb, []).append((node, e))
        if not nxt:
            break
        seen |= nxt
        frontier = nxt
    # ★ 收齐「核心的**直接**邻居」：可信边 + 弱边都要收
    #   ⚠ 2026-09-27 修的真 bug：首版把弱边邻居塞进 `nbr` 却**没塞进 `seen`**
    #     ⇒ 分区循环只遍历 `seen - core_set` ⇒ 弱边邻居**被静默丢弃**（`may_affect=0`）✗✓
    #     而判据 §1 要求四个分区**齐备**；静默丢节点正是本项目最忌的失效 ✗
    for node in list(core_set):
        # ★★ 同一套枢纽抑制**必须贯穿两处**
        #   ⚠ 2026-09-27 修的真 bug：本循环首版**绕过了 `deg > hub_thr` 检查** ✗✓
        #     实测后果：`验收台账` 任务里 core 含 `forge_weight_module/验收台账.jsonl`
        #     （度数 **1431**）⇒ 一次把它 1431 个邻居全拉进来
        #     ⇒ 子图 1337 节点 = 全图 **23.6%**，远超判据 ①-c 的 5% ✗
        #   ⇒ 枢纽在 core 里时，**报告它、但不展它的邻居** ✓
        if deg.get(node, 0) > hub_thr:
            hub_blocked.add(node)
            continue
        for pool, key in ((out_adj.get(node, []), "to"), (in_adj.get(node, []), "from")):
            for e in pool:
                nb = e.get(key)
                if nb and nb not in seen:
                    nbr.setdefault(nb, []).append((node, e))
    seen |= set(nbr.keys())          # ← 弱边邻居必须并入，否则会消失 ✓

    # ── ③ 分区
    #
    # ★★ 2026-09-27 修的**真缺陷**（被 Golden Task Set 判据 ⑤-3 抓到）：
    #   现象：任务「导航模块」的 `must_check` 里出现了 `forge_weight_module/验收台账.jsonl`
    #        —— 一个**度数 1431 的枢纽**，与寻路导航**毫无关系** ✗✓
    #   根因：它落进 must_check 的唯一理由是「**它引用了 core 里的某个文件**」（B-*/verified）。
    #        ★ 但它引用 **5322** 个文件 ——
    #          **一个引用"所有东西"的节点，对"相关性"零信息量** ✗
    #   ⇒ 原设计的枢纽抑制**只挡「继续扩」，没挡「被当成必须检查」** —— 这是**半个机制** ✗✓
    #   ⇒ 修法：**枢纽邻居一律降级到 `may_affect`**，并带 `hub_neighbor` 标记说明原因。
    #     判据依据：阈值本来就是本工作区度数分布的 P99（自适应），枢纽的定义没变；
    #     变的只是"枢纽出现在结果里时**算不算可信邻居**" ✓
    #   ★ 为什么不是"直接丢掉"：**宁可标注，不要静默消失** ——
    #     它确实提到了 core，人工仍可能需要看它，只是**不该被推成"必须检查"** ✓
    must, may = [], []
    hub_demoted = []
    # ★★ 2026-09-27（第 16 轮）：core 节点的「靠什么命中」逐节点算一次（判据 `目标6` §H2）
    #   ★ **只算不改**：不参与任何取舍 ⇒ zone / 计数 / 成员一律不变 ✓
    _head_of = {}
    for _r in man:
        _head_of[_r["path"]] = _r.get("head") or ""
    cls_of = {p: _focus_match_class(p, _head_of.get(p, ""), terms) for p in core_set}
    _mc = {"named": 0, "dir": 0, "head": 0}
    for _c in cls_of.values():
        if _c in _mc:
            _mc[_c] += 1
    for p in sorted(seen - core_set):
        # ★★ 2026-09-27（第 13 轮）：候选边**先确定性排序**再取首条（判据 `目标2` §B2）
        #   ⚠ 原来直接 `nbr.get(p, [])` —— 而它的**追加顺序**取决于 `frontier`（set）的遍历序
        #     ⇒ 同一任务两次运行的「代表边」不同（via/snippet/evidence_class/verification_state）✗✓
        evs = sorted(nbr.get(p, []), key=representative_edge_key)
        strong = [x for x in evs
                  if str(x[1].get("evidence_class") or "").startswith(("A", "B"))
                  and x[1].get("verification_state") == "verified"]
        is_hub = deg.get(p, 0) > hub_thr
        if strong and not is_hub:
            must.append((p, strong[0]))
        else:
            if strong and is_hub:
                hub_demoted.append((p, deg.get(p, 0)))
            may.append((p, evs[0] if evs else (None, {})))

    # ★★ 2026-09-27 补：**硬规矩 ①「0 命中 ≠ 不存在」必须显式说出口**
    #   ⚠ 实测发现（`_验收二期.py` 的真实工作区扫描）：`focus "引用索引"` 在两个工作区
    #     都给出 `core=0 / not_loaded=全图`，而输出里**一句提示都没有** ✗✓
    #   ⇒ 这正是本工具反复强调的最危险失效：「**看起来像「没有这种东西」的静默空结果**」✗
    #   ⇒ 一次「任务词在 path/head 里没命中」很容易被读成「工作区里没有相关文件」，
    #     而真相只是「**这个词没出现在文件名或正文开头**」—— 完全是两件事 ✓
    if total_core == 0:
        note("★ `core` 为 **0**：任务词 %s 在**文件名 / 正文开头**里**没有**命中任何文件。"
             "★ 这**不等于**「工作区里没有相关内容」—— 它们可能出现在正文中部、"
             "或用了别的说法 ✗✓。⇒ 换个词、或先用 `find` 探一下再 `focus`" % terms)
    if hub_blocked:
        note("★ 本次有 %d 个节点因**度数超阈值**（%s）被抑制：它们**出现在结果里**，"
             "但**没有**被当作跳板继续扩 —— 否则一次就能把全图拉进来 ✗✓"
             % (len(hub_blocked), hub_thr))
    if hub_demoted:
        note("★ 另有 %d 个**枢纽邻居**被从 `must_check` **降级**到 `may_affect`（度数 %s）："
             "它们确实提到了 core 里的节点，但**一个引用几千个文件的节点对「相关性」零信息量** "
             "⇒ 不该被推成「必须检查」✗✓。明细见行上的 `hub_neighbor_degree`"
             % (len(hub_demoted), [d for _, d in hub_demoted[:5]]))
    # ★★ 2026-09-27（Phase 4 第 12 轮）：**超线必须自己说出口**（判据 M1/M2/M3）
    #   实测动机：判据 ①-c 的当前状态是**部分通过（8/12）**，尾巴到 **11.16%**；
    #     本轮 30 词复现 **11/30 ≥5%**，最坏 **66.13%**（`动态产出` 一个词）。
    #   ★ 而"跑之前能不能预测"已**实测否决**（判据见 `验收判据_第四期_目标1.md`）：
    #       宽度 ρ=0.788/0.784 · Σcore度数 ρ=0.901/0.758 · 扩张比 ρ=0.167/−0.430
    #       ⇒ 三个便宜摘要量**没有一个**同时过 0.80 ⇒ 只能**报告**，不能**预警** ✗✓
    #   ★ 与「0 命中 ≠ 不存在」「覆盖率不足」同族：**静默的过宽结果最危险** ✓
    _tot = len(core) + len(must) + len(may)
    _pct = round(100.0 * _tot / len(man), 2) if man else 0.0
    _over = _pct >= FOCUS_OVERSHOOT_PCT
    if _over:
        note("★ 本次任务子图 = **%.2f%%**（%d / %d 个文件）≥ 判据 ①-c 的 %.1f%% 线 —— "
             "★ 这**不是**「相关的东西很多」，而是**任务词太宽**（实测多为目录名或通用词）✗✓。"
             "★ 且超线**在跑之前无法预测**（三个便宜摘要量都没到 0.80）"
             "⇒ 要的是「这个任务看哪些文件」请换更具体的词；"
             "若确实要这一级，必须明白**下面这份子图覆盖了大半个工作区** ✗"
             % (_pct, _tot, len(man), FOCUS_OVERSHOOT_PCT))
    emit(cover(meta, "focus", ["manifest:path", "manifest:head", "edges.jsonl"],
               len(core) + len(must) + len(may),
               {"task": args.task, "terms": terms, "hops": args.hops,
                "core_total_before_limit": total_core,
                "core_limited_to": args.limit,
                # ★ 判据 M3：子图占比与超线布尔**必须**由同一批数字算出，且可被调用方直接核 ✓
                #   `subgraph_pct == round(100*(core+must+may)/files_indexed, 2)`
                "subgraph_pct": _pct,
                "subgraph_overshoots_5pct": _over,
                # ★ 判据 `目标6` H-1：core 按"靠什么命中"分级的计数（三项之和 == zone_counts.core）✓
                #   ★ 只**标注**，不改取舍 ⇒ 见 `_focus_match_class` 的说明 ✗
                "core_match_counts": _mc,
                # ★ 枢纽抑制的**依据必须随结果给出**（阈值 + 来源 + 被抑制数）✓
                "hub_threshold": hub_thr, "hub_threshold_source": thr_src,
                "hub_suppressed_nodes": len(hub_blocked),
                # ★ 新增：被从 must_check 降级的枢纽邻居数（判据 ⑤-3 逼出来的）✓
                "hub_demoted_from_must_check": len(hub_demoted),
                "edges_read": medges,
                "zone_counts": {"core": len(core), "must_check": len(must),
                                "may_affect": len(may),
                                "not_loaded": len(man) - len(seen)}}, man=man))
    for sc, p, why in scored:
        emit({"rec": "row", "zone": "core", "path": p, "score": sc, "why": why,
              # ★ 判据 `目标6` H-1：这一条 core 是**靠什么**命中的（named/dir/head）✓
              "match_class": cls_of.get(p)})
    for p, (via, e) in must:
        emit({"rec": "row", "zone": "must_check", "path": p, "via": via,
              # ★ 判据 `目标6` H-1：它的来路 core 节点是**靠什么**命中的 ⇒ 调用方可知情 ✓
              "via_class": cls_of.get(via),
              "evidence_class": e.get("evidence_class"),
              "verification_state": e.get("verification_state"),
              "hub_neighbor_degree": None,
              "snippet": e.get("snippet"),
              **({"line": e["line"], "source_reader": e["source_reader"]}
                 if e.get("source_reader") else {})})
    _hubdeg = {p: d for p, d in hub_demoted}
    for p, (via, e) in may:
        emit({"rec": "row", "zone": "may_affect", "path": p, "via": via,
              "via_class": cls_of.get(via),
              "evidence_class": e.get("evidence_class"),
              "verification_state": e.get("verification_state"),
              # ★ 非 None 表示：它本来够格进 must_check，只因是枢纽被降级 ⇒ 调用方可知情 ✓
              "hub_neighbor_degree": _hubdeg.get(p)})
    # ★ 判据 ①-d：not_loaded 必须给数量（不是空数组了事）✓
    emit({"rec": "row", "zone": "not_loaded", "count": len(man) - len(seen),
          "means": "★ 这些节点**没有**被纳入本次任务子图 —— 不是因为它们无关，"
                   "而是因为任务词没有命中它们、且它们不在 core 的 %d 跳内 ✗✓" % _hops_eff})
    return 0


def cmd_ensure(args):
    """★ Lattice 第二期③：**会话入口** —— 检查代际 → 按需增量 → 报告做了什么。

    ★ 为什么不做常驻进程（判决 T2）：
      GPT 提案自己也说「不要 daemon，改事件触发」✓ 本命令就是那个「事件」：
      agent 每开新会话调一次即可，**无守护、无监听、无后台残留** ✓
    ★ 什么时候算"陈旧"：交给 `staleness_probe`（有界探针）——
      它**只能证明陈旧，不能证明新鲜** ⇒ 未检出时**不重建**，但会明说"未检出"✓
    """
    from wsidx_core.panels import indexed_boundaries, panel_boundaries, panel_lock

    root = os.path.abspath(args.root)
    idx = load_index(args, need_edges=False)
    if not idx:
        emit({"rec": "meta", "cmd": "ensure", "root": root, "ok": False,
              "action": "none", "error": "还没有索引",
              "hint": "先跑 `wsidx build --root \"%s\"`" % root})
        return 2
    man, _, meta = idx
    index_path = (getattr(meta, "index_dir", None) or meta.get("_index_dir"))
    gen0 = meta.get("generation")
    boundaries = panel_boundaries(root)
    scope_changed = boundaries != indexed_boundaries(meta)
    st = staleness_probe(root, meta, [] if scope_changed else man, index_path=index_path)
    integrity = baseline_integrity(meta)
    modules = AnalysisModules(getattr(args, "disable_module", ()))
    panel_anchors = bool((meta.get("analysis_profile") or {}).get("panel_anchor_revision"))
    requested_profile = analysis_profile(args.content_cap_mb, modules, boundaries, panel_anchors, root=root)
    profile_changed = meta.get("analysis_profile") != requested_profile
    emit({"rec": "meta", "cmd": "ensure", "root": root,
          "generation_before": gen0,
          "baseline_integrity": integrity,
          **({"panel_scope_changed": scope_changed} if boundaries or scope_changed else {}),
          "analysis_profile_changed": profile_changed,
          "freshness": st.get("state"),
          "probe": {"checked": st["checked"], "changed": st["changed"],
                    "unknown": st["unknown"], "state": st["state"],
                    "probe": st["probe"], "verdict": st["verdict"]}})
    if integrity != "complete":
        if not args.rebuild:
            emit({"rec": "row", "action": "baseline-incomplete", "rebuilt": False,
                  "means": "★ 索引基线完整性=%s；即使有界探针未检出变化也不报 fresh。"
                           "请用 --rebuild 重建基线 ✗✓" % integrity})
            return 0
    if profile_changed and not args.rebuild:
        emit({"rec": "row", "action": "analysis-profile-changed", "rebuilt": False,
              "means": ("当前子面板边界与索引不同。加 --rebuild 可刷新。" if scope_changed
                        else "当前分析模块或内容上限与索引不同。加 --rebuild 可刷新。")})
        return 0
    if not profile_changed and not st["stale"] and st["state"] == "not-detected" and integrity == "complete":
        emit({"rec": "row", "action": "fresh", "rebuilt": False,
              "means": "★ 未检出变化 ⇒ **不重建**。★ 但这**不等于**索引是最新的 —— "
                       "探针只抽样重扫了 %d 个文件 ✗✓" % st["checked"]})
        return 0
    if st["state"] == "unknown" and not args.rebuild:
        emit({"rec": "row", "action": "unknown", "rebuilt": False,
              "means": "★ 抽样里有文件缺少可核验的内容指纹 ⇒ 不能判一致；"
                       "如需刷新基线，请显式加 --rebuild ✗✓"})
        return 0
    if not args.rebuild:
        emit({"rec": "row", "action": "stale-detected", "rebuilt": False,
              "means": "★ 检出陈旧但**未重建**（需显式 --rebuild）⇒ 后续查询会带 STALE_INDEX"})
        return 0
    t0 = time.time()
    with panel_lock(root):
        result = build_index(
            root, content_cap_mb=args.content_cap_mb, modules=modules,
            boundaries=panel_boundaries(root), incremental=True, panel_anchors=panel_anchors,
            execution=execution_for(args, "build"),
        )
    for record in result.records:
        emit(record)
    dt = time.time() - t0
    published = result.meta
    emit({"rec": "row", "action": "rebuilt", "rebuilt": True,
          "build_exit": 0, "seconds": round(dt, 2),
          "generation_after": published.get("generation"),
          "baseline_integrity_after": baseline_integrity(published),
          "incremental": published.get("incremental"),
          "means": "★ 会用增量；★ 若名字表变了，`build` 内部会**自动退回全量**并写明原因 ✓"})
    return 0


def _focus_match_class(rel, head, terms):
    """★ `focus` 的 core 节点「**是靠什么命中的**」（Phase 4 第 16 轮，判据 `目标6` §H2）

    ★★ 为什么要有它（前几轮实测，不是推测）：
      · 第 13 轮：`core` 里**非文件名**命中占比很高（`探索第` 的 head 命中 = 93/128 = **73%**）
      · 第 15 轮：受控夹具证明**污染能从 core 传播进 must_check**（1/1）；
        真实工作区代理：must_check 行里 **71.07%** 经由弱命中的 core
        （分流：仅目录段 56.77% / 仅正文首行 **14.30%**）
      · ★ 而这些**调用方在输出里读不到** —— 只能靠外部分析 ⇒ 无法据此行动 ✗✓
    ⇒ 本函数把"靠什么命中"变成一个**机器可读的字段**（只**标注**，不改任何取舍）✓

    ★ 判定序（**先写死**，级间优先级 `named` > `dir` > `head`；多词任务任一命中即算该级）：
        named ：任务词出现在**文件名**（basename）里
        dir   ：不在文件名里，但出现在**某个目录段**里
        head  ：不在文件名、也不在目录段，但出现在 **head**（正文首个非空行）里
    ★ `dir` / `head` 的**正当性仍未验证**（第 13 轮已证"目录命中"可能就是任务对象本身）
      ⇒ 这是**标注**，不是判定：**不许**读成"弱命中已被过滤"✗
    """
    p = (rel or "").replace("\\", "/")
    parts = p.split("/")
    base = parts[-1].lower()
    dirs = "/".join(parts[:-1]).lower()
    hl = (head or "").lower()
    ts = [t.lower() for t in (terms or []) if t]
    for t in ts:
        if t in base:
            return "named"
    for t in ts:
        if t in dirs:
            return "dir"
    for t in ts:
        if t in hl:
            return "head"
    return None
