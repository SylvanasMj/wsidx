"""Edge graph vocabulary and name maps: evidence classes, edge types, distances."""

from collections import Counter
import os
import re

from wsidx_core.contracts import SUBMODULE_CANDIDATE

RX_KFILE = re.compile(r"^(?:claim_)?[Kk](\d{1,4})[_.]")
RX_EV_IMPORT = re.compile(r"(^\s*(?:from|import)\s+[\w\.]*|^\s*#\s*include\s*[\"<]?)$")
RX_EV_GUIDE = re.compile(r"(见|详见|参考|参见|依据|按照|调用|执行|运行|读|查)\s*$")
RX_EV_PATH = re.compile(r"[/\\][\w\u4e00-\u9fff\-\. ]*$")
RX_EV_ASSIGN = re.compile(r"(=\s*[\"']?|:\s*[\"']?)$")


# ★ 映射表**先写死**（判据 ①-3：实现前就定，不许事后调参）✓
EDGE_TYPE_BY_EVIDENCE = {
    "A-import": "dependency",
    # 其余全部 B-* / C-bare ⇒ reference（见 edge_type_of 的默认分支）
}
RESOLVED_PATH_EVIDENCE = {"python-import": "A-import", "python-dynamic-import": "A-import",
                          SUBMODULE_CANDIDATE: "A-import", "relative-path": "B-path"}


def winning_degree(degrees):
    highest = max(degrees)
    return highest if highest > 0 and degrees.count(highest) == 1 else None


def score_relations(edges, fingerprints, indegree):
    """Score each complete source/token group. Counts may come from a pinned index."""
    groups = {}
    for edge in edges:
        groups.setdefault((edge["from"], edge["token"], edge["form"]), []).append(edge)
    for group in groups.values():
        distance = min(edge["scope_distance"] for edge in group)
        near = [edge for edge in group if edge["scope_distance"] == distance]
        best_degree = None
        complete = len(group) == group[0]["candidates"]
        if group[0]["form"] == SUBMODULE_CANDIDATE:
            resolution = "binding-unknown"
        elif complete and len(group) == 1:
            resolution = "unique"
        elif (complete and (digest := fingerprints.get(group[0]["to"]))
              and all(fingerprints.get(edge["to"]) == digest for edge in group[1:])):
            resolution = "content-identical"
        else:
            resolution = "ambiguous"
            best_degree = winning_degree([indegree(edge["to"]) for edge in near])
        for edge in group:
            edge.pop("tie_break", None)
            edge.pop("tie_break_is_guess", None)
            edge["nearest"] = edge["scope_distance"] == distance
            edge["resolution"] = resolution
            verified = (resolution != "binding-unknown" and edge["candidates"] == 1 and edge["nearest"]
                        and (edge["form"] in RESOLVED_PATH_EVIDENCE or edge["scope_distance"] <= 2))
            edge["verification_state"] = "verified" if verified else "candidate"
            # The legacy hint is keyed by the winning degree of the nearest candidates.
            if best_degree is not None and indegree(edge["to"]) == best_degree:
                edge["tie_break"] = "indegree-prior"
                edge["tie_break_is_guess"] = True


def verified_python_import(edge):
    return edge.get("form") == "python-import" and edge.get("verification_state") == "verified"


def reference_count(edge):
    count = edge.get("count")
    return {"count": count} if isinstance(count, int) and count > 1 else {}


def related_import_hint(first, distance, edge, snippet_pad):
    if distance == 2 and first and first[0] == 1 and first[2] and verified_python_import(edge):
        try:
            from wsidx_core.python_imports import matching_import_name
        except ModuleNotFoundError as exc:
            if exc.name != "wsidx_core.python_imports":
                raise
            return {}
        if hint := matching_import_name(first[1], edge, snippet_pad):
            return {"import_hint": hint}
    return {}


def related_paths(edges_for_target, seeds, depth):
    frontier = set(seeds)
    visited = set(seeds)
    related = {}
    for distance in range(1, depth + 1):
        next_frontier = set()
        for target in sorted(frontier):
            for edge in edges_for_target(target):
                parsed_import = verified_python_import(edge)
                if distance > 1 and not parsed_import:
                    continue
                source = edge["from"]
                if source not in seeds:
                    previous = related.get(source)
                    if previous is None or (parsed_import and not previous[2]):
                        related[source] = (distance, edge, parsed_import)
                if parsed_import and source not in visited:
                    next_frontier.add(source)
        if not next_frontier:
            break
        visited.update(next_frontier)
        frontier = next_frontier
    return related


def relation_counts(edges):
    counters = {"verification_states": Counter(dict.fromkeys(("verified", "candidate", "unknown", "invalid"), 0)),
                "resolution_counts": Counter(dict.fromkeys(("unique", "content-identical", "ambiguous",
                                                            "heuristic-resolvable"), 0)),
                "evidence_class_counts": Counter(), "edge_type_counts": Counter()}
    ambiguous = nearest = 0
    for edge in edges:
        ambiguous += bool(edge.get("ambiguous"))
        nearest += bool(edge["nearest"])
        counters["verification_states"][edge["verification_state"]] += 1
        counters["resolution_counts"][edge["resolution"]] += 1
        counters["resolution_counts"]["heuristic-resolvable"] += edge.get("tie_break") == "indegree-prior"
        evidence = edge.get("evidence_class") or "C-bare"
        counters["evidence_class_counts"][evidence] += 1
        counters["edge_type_counts"][edge.get("edge_type") or edge_type_of(evidence)] += 1
    return {"ambiguous_edges": ambiguous, "nearest_edges": nearest, **counters}


def edge_type_of(evidence_class):
    """★ `edge_type` = `evidence_class` 的**纯函数**（判据 ①-2）。

    ★ 判据 ①-2 的反例条件：本函数**只许**看 `evidence_class` 这一个入参。
      给它加任何别的信息（正文、路径、邻居、模型输出）都会让 `edge_type` 从
      「确定性派生」退化成「语义猜测」⇒ **判失败** ✗✓
    """
    return EDGE_TYPE_BY_EVIDENCE.get(evidence_class, "reference")


def evidence_class_of(pre, post):
    """按 token **前后紧邻字符**判证据形态。★ 顺序必须固定，否则同一文本会因规则先后而变类 ✓

    ★ 绝不看远处的词、绝不调用任何模型 —— 判据 ④-e 要求「不引入语义」✓
    """
    if pre.endswith("`") and post.startswith("`"):
        return "B-backtick"
    if (pre.endswith('"') or pre.endswith("'")) and (post.startswith('"') or post.startswith("'")):
        return "B-quote"
    if RX_EV_IMPORT.search(pre):
        return "A-import"
    if RX_EV_PATH.search(pre):
        return "B-path"
    if RX_EV_GUIDE.search(pre):
        return "B-guide"
    if RX_EV_ASSIGN.search(pre):
        return "B-assign"
    return "C-bare"


# ══════════════════════════════════════════════════════════════════════
# 基础 IO
# ══════════════════════════════════════════════════════════════════════
def scope_distance(a, b):
    """两个文件在**目录树上的距离**：0 = 同目录，越大越远。

    ★ 为什么需要它（2026-09-27 加，有实测依据）：
      我们 25.3% 的边是歧义的（同一个文件名对多个位置）。而
      `ultra-fabric` 的 code-map 研究（§11, G1）实测：把「按名字链到所有同名定义」
      换成**按 import 作用域解析**之后，跨文件假边 **2457 条(37.9%) → 0 条** ✓
      ⇒ 中文文档工作区没有 import，但**目录邻近**是它的天然代偿 ✓
    ★ 注意：它只**加信息**（多一个字段），不删边 ——
      因为同一份研究（§11 末尾）记录了一个**负面结果**：把依赖通道修「对」之后，
      留出集召回反而从 0.153 掉到 0.119，最后**被回滚** ✗✓
      ⇒ 教训：提高精度可能伤召回 ⇒ **默认全留，把过滤权交给调用方** ✓
    """
    da = os.path.dirname(a).split("/") if os.path.dirname(a) else []
    db = os.path.dirname(b).split("/") if os.path.dirname(b) else []
    c = 0
    for x, y in zip(da, db):
        if x != y:
            break
        c += 1
    return (len(da) - c) + (len(db) - c)








# ══════════════════════════════════════════════════════════════════════
# build —— 建索引
# ══════════════════════════════════════════════════════════════════════
def name_maps_of(manifest):
    """从清单算出**完整的名字表**（filename → [路径]、K编号 → [路径]）。

    ★ 遗留②的正确性核心：边的定义是
      「对每个文件 F 的每个 token T，连到 `name_map[T]` 里的**每个**目标」
      ⇒ **只要名字表逐项相同**，未变文件的边就逐条不变 ⇒ 增量**可证明精确** ✓
      ⇒ 反之，名字表一变，**任意**文件都可能受影响 ⇒ 必须全量重建 ✗
    ★ 为什么不能只比"名字集合"或"候选个数"：
      ① 集合相同但**候选名单**不同（删 X 加 Z，同名数不变）⇒ 边的目标变了，集合比不出来 ✗
      ② 只比个数更弱（2→2 也可能换了人）✗✓
      ⇒ 必须比 **token → 有序路径列表** 的**完整映射** ✓
    """
    nm, km = {}, {}
    for r in manifest:
        b = os.path.basename(r["path"])
        nm.setdefault(b.lower(), []).append(r["path"])
        mk = RX_KFILE.match(b)
        if mk:
            km.setdefault("K" + str(int(mk.group(1))), []).append(r["path"])
    return ({k: sorted(v) for k, v in nm.items()},
            {k: sorted(v) for k, v in km.items()})


def representative_edge_key(pair):
    """Prefer stronger, verified evidence and break ties by source location."""
    via, e = pair
    cls = str(e.get("evidence_class") or "")
    rank = 0 if cls.startswith("A") else (1 if cls.startswith("B") else 2)
    ver = 0 if e.get("verification_state") == "verified" else 1
    try:
        line = int(e.get("line") or -1)
    except (TypeError, ValueError):
        line = -1
    try:
        off = int(e.get("token_offset") or -1)
    except (TypeError, ValueError):
        off = -1
    return (rank, ver, str(via or ""), str(e.get("form") or ""), line, off,
            str(e.get("token_literal") or ""))
