"""Control commands: cross-space index and cochange."""

import io
import json
import os
import time

from wsidx_core.cochange import git_commits, cochange_pairs, cochange_metrics, orient_cochange
from wsidx_core.contracts import CROSS_SPACE_FILE, INDEX_DIRNAME, REGISTRY_FILE, SCHEMA
from wsidx_core.freshness import baseline_integrity
from wsidx_core.generation_store import current_index_dir, generation_id_at, is_sqlite_index, read_metadata, scan_anchors
from wsidx_core.report import emit, note
from wsidx_core.spaces import discover_spaces, load_name_maps, load_control_config, space_health
from wsidx_core.store import load_edges_for_target
from wsidx_core.text_reader import read_text


def cmd_index(args):
    """L0 注册表：build / list / refs"""
    root = os.path.abspath(args.root)
    outdir = os.path.join(root, INDEX_DIRNAME)

    if args.action == "list":
        rp = os.path.join(outdir, REGISTRY_FILE)
        if not os.path.isfile(rp):
            emit({"rec": "meta", "cmd": "index list", "root": root, "ok": False,
                  "error": "没有注册表",
                  "hint": "先跑 `wsidx index build --root \"%s\"`" % root})
            return 2
        try:
            reg = json.loads(read_text(rp) or "{}")
        except Exception as ex:
            # ★ 注册表被外部改坏 ⇒ 结构化报错，不许拿未捕获异常退出 1（那会被误读成"程序崩了"）✓
            emit({"rec": "error", "cmd": "index list", "ok": False, "kind": "RegistryParseError",
                  "message": str(ex), "exit_code": 4,
                  "hint": "★ 注册表解析失败 ⇒ **不是**「没有子空间」；"
                          "要么修好它，要么重跑 `index build` 覆盖它 ✗✓"})
            return 4

        cfg, cfgp = load_control_config(root)
        cfg_spaces = (cfg or {}).get("spaces") or {}
        n_flags = 0
        rows_out = []
        managed_index_bytes = 0
        for s in reg.get("spaces", []):
            lab, relp = s.get("label"), s.get("path")
            sp_path = os.path.join(root, relp.replace("/", os.sep)) if relp else None
            if sp_path and os.path.isdir(sp_path):
                space_index = current_index_dir(sp_path)
                h = space_health(sp_path, s, deep=bool(getattr(args, "deep", False)),
                                 index_path=space_index)
                if is_sqlite_index(space_index):
                    managed_index_bytes += space_index.database.stat().st_size
                else:
                    for name in ("edges.jsonl", "manifest.jsonl"):
                        artifact = os.path.join(space_index, name)
                        if os.path.isfile(artifact):
                            managed_index_bytes += os.path.getsize(artifact)
            else:
                h = {"health": "missing-dir", "health_flags": ["该空间目录已不存在"],
                     "baseline_integrity": "unknown"}
            # ★ ②-3/②-4：人手写的领域知识 —— **只透传，绝不自己编**（②-6）
            decl = cfg_spaces.get(lab) or cfg_spaces.get(relp) or {}
            if not isinstance(decl, dict):
                decl = {}
            row = {"space": lab, "path": relp,
                   "files": s.get("files"), "edges": s.get("edges"),
                   "coverage_ratio": s.get("coverage_ratio"),
                   "external_anchors": s.get("external_anchors"),
                   "built_at": s.get("built_at"),
                   "health": h.get("health"),
                   "health_flags": h.get("health_flags") or [],
                   "artifact_version": h.get("artifact_version"),
                   "artifact_schema_ok": h.get("artifact_schema_ok"),
                   "baseline_integrity": h.get("baseline_integrity"),
                   "snapshot_generation": h.get("registry_snapshot_generation"),
                   "current_generation": h.get("sub_index_generation"),
                   "generation_lag": h.get("generation_lag"),
                   "snapshot_matches_now": h.get("snapshot_matches_now"),
                   # ★★ ②-3/②-4：**声明式**信息 —— `declared:false` 表示**没人写过**，
                   #   工具**不会**替人编一个 role（那等于凭空造领域知识）✗✓
                   "declared": bool(decl),
                   "role": decl.get("role"),
                   "maintenance": decl.get("maintenance"),
                   "exposes": decl.get("exposes"),
                   "depends_on": decl.get("depends_on"),
                   "declared_note": None if decl else
                   "★ 该空间**没有**声明 role/exposes/depends_on ⇒ 不是「没有这些东西」，"
                   "而是**没人写过** ⇒ 想要就写 `<root>/.wsidx.control.json` ✗✓",
                   # ★ ②-1 深查结果（只在 --deep 时有值）
                   "deep_edges_checked": (h.get("deep") or {}).get("lines"),
                   "deep_missing_fields": (h.get("deep") or {}).get("missing"),
                   "incomplete": None if ("label" in s and "path" in s) else
                   "★ 该条缺少 label/path 字段（注册表可能被外部改过）"}
            rows_out.append(row)
            n_flags += len(row["health_flags"])

        emit({"rec": "meta", "cmd": "index list", "root": root,
              "built_at": reg.get("built_at"), "spaces": len(reg.get("spaces", [])),
              "cross_space_edges": reg.get("cross_space_edges"),
              # ★ ②-5：控制面**不该装细节** —— 把注册表体积与它管理的索引总体积一起报出来，
              #   让"上层只存摘要"这句话**可核验**（而不是靠嘴说）✓
              "control_plane_bytes": os.path.getsize(rp) if os.path.isfile(rp) else None,
              "managed_index_bytes": managed_index_bytes,
              "spaces_with_health_flags": sum(1 for r in rows_out if r["health_flags"]),
              "total_health_flags": n_flags,
              "control_config": (cfgp if cfg else None),
              "control_config_error": (cfg or {}).get("__error__"),
              "notice": ("★ 上面每行的 `health_flags` 是**这个子空间自己报的**问题；"
                         "★ 若出现 `STALE_REGISTRY`，说明注册表里的数字**已经过期** —— "
                         "那不是「索引坏了」，是「**摘要没跟上**」✗✓"
                         if n_flags else
                         "★ 本次 %d 个子空间**都没有**报健康问题" % len(rows_out))})
        for row in rows_out:
            emit(dict(row, rec="row"))
        return 0

    if args.action == "refs":
        # 合并视图：本地边 + 跨空间边
        spaces = {lab: (p, pinned_index) for lab, p, pinned_index in discover_spaces(root)}
        target = args.targets[0] if args.targets else ""
        # target 形如 "A/a_doc.md"（空间限定）或 "a_doc.md"（根空间）
        lab = "."
        rel = target
        if "/" in target and target.split("/")[0] in spaces:
            lab, rel = target.split("/", 1)
        sp, pinned_index = spaces.get(lab, (None, None))
        rows = []
        if sp:
            incoming, _ = load_edges_for_target(sp, rel, index_path=pinned_index)
            rows.extend(dict(edge, scope="local", space=lab) for edge in incoming)
        xp = os.path.join(outdir, CROSS_SPACE_FILE)
        if os.path.isfile(xp):
            for line in io.open(xp, encoding="utf-8-sig"):
                if not line.strip():
                    continue
                e = json.loads(line)
                if e.get("to") == target:
                    rows.append(e)
        emit({"rec": "meta", "cmd": "index refs", "root": root, "target": target,
              "spaces": len(spaces), "hits": len(rows),
              "searched_forms": ["各空间 edges.jsonl:to", "cross_space.jsonl:to"],
              "notice": None if rows else
              "★ 0 命中 ≠ 不存在。本次只在【已建索引的空间】里查过；"
              "未建索引的目录、未做到跨空间解析的 token 都不在其中 ✗✓"})
        for e in rows:
            emit({"rec": "row", "path": e["from"], "to": e["to"], "form": e.get("form"),
                  "cross_space": e.get("cross_space", False), "space": e.get("space"),
                  "line": e.get("line"), "snippet": e.get("snippet"),
                  "verification_state": e.get("verification_state"),
                  **({"source_reader": e["source_reader"]} if e.get("source_reader") else {})})
        return 0

    # ── action == "build"
    spaces = discover_spaces(root)
    if not spaces:
        emit({"rec": "meta", "cmd": "index build", "root": root, "ok": False,
              "error": "没有发现任何空间（根或子目录下都没有 .wsidx/manifest.jsonl）",
              "hint": "先对至少一个空间跑 `wsidx build`"})
        return 2

    # 全局名字表：token -> [(空间标签, 空间内路径)]
    gname, gk = {}, {}
    reg_spaces = []
    for lab, sp, pinned_index in spaces:
        nm, km = load_name_maps(sp, index_path=pinned_index)
        for k, v in nm.items():
            for p in v:
                gname.setdefault(k, []).append((lab, p))
        for k, v in km.items():
            for p in v:
                gk.setdefault(k, []).append((lab, p))
        m = read_metadata(pinned_index)
        integrity = baseline_integrity(m)
        reg_spaces.append({
            "label": lab, "path": os.path.relpath(sp, root).replace("\\", "/"),
            "files": m.get("files"), "edges": m.get("edges"),
            "coverage_ratio": (m.get("coverage") or {}).get("coverage_ratio"),
            "external_anchors": m.get("external_anchors"),
            "verification_states": m.get("verification_states"),
            "built_at": m.get("built_at"), "generation": m.get("generation"),
            **({"generation_id": generation_id_at(pinned_index)} if is_sqlite_index(pinned_index) else {}),
            "baseline_integrity": integrity,
            "status": ("missing-meta" if not m else
                       "healthy" if integrity == "complete" else
                       "baseline-incomplete" if integrity == "incomplete" else
                       "baseline-unknown"),
        })

    # ★ 跨空间解析：拿每个空间的外部锚点，去【别的】空间的名字表里找 ✓
    cross, cross_ambig = [], 0
    anchor_tables = {"filename": gname, "knumber": gk}
    for lab, sp, pinned_index in spaces:
        for x in scan_anchors(pinned_index):
            table = anchor_tables.get(x["form"])
            if table is None:
                continue
            cands = [(l, p) for (l, p) in table.get(x["token"], []) if l != lab]
            if not cands:
                continue
            for (tl, tp) in cands:
                to_q = ("%s/%s" % (tl, tp)) if tl != "." else tp
                fr_q = ("%s/%s" % (lab, x["from"])) if lab != "." else x["from"]
                cross.append({
                    "from": fr_q, "to": to_q, "form": x["form"],
                    "token": x["token"], "token_literal": x.get("token_literal"),
                    "line": x.get("line"), "token_offset": x.get("token_offset"),
                    "snippet": x.get("snippet"),
                    **({"source_reader": x["source_reader"]} if x.get("source_reader") else {}),
                    "from_space": lab, "to_space": tl,
                    "cross_space": True,
                    "candidates": len(cands),
                    # ★ 跨空间边**不**标 verified：我们没有做目录距离/作用域判断，
                    #   只是"名字对上了" ⇒ 按 P0 纪律，只能算 candidate ✓
                    "verification_state": "candidate",
                })
            if len(cands) > 1:
                cross_ambig += 1

    os.makedirs(outdir, exist_ok=True)
    xpath = os.path.join(outdir, CROSS_SPACE_FILE)
    with io.open(xpath, "w", encoding="utf-8", newline="\n") as f:
        for e in sorted(cross, key=lambda e: (e["from"], e["to"])):
            f.write(json.dumps(e, ensure_ascii=False) + "\n")

    reg = {
        "schema": SCHEMA, "root_hint": root,
        "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "spaces": reg_spaces,
        "cross_space_edges": len(cross),
        "cross_space_ambiguous_tokens": cross_ambig,
        "caveat": ("★ 跨空间边只做「名字对上了」这一步，**没有**做作用域判断 ⇒ "
                   "一律标 candidate，不得当高可信依赖用 ✗✓"),
    }
    with io.open(os.path.join(outdir, REGISTRY_FILE), "w",
                 encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(reg, ensure_ascii=False, indent=2) + "\n")

    emit({"rec": "meta", "cmd": "index build", "root": root,
          "spaces": len(spaces), "cross_space_edges": len(cross),
          "caveat": reg["caveat"]})
    for s in reg_spaces:
        emit({"rec": "row", "space": s["label"], "files": s["files"],
              "edges": s["edges"], "external_anchors": s["external_anchors"],
              "coverage_ratio": s["coverage_ratio"],
              "baseline_integrity": s["baseline_integrity"], "status": s["status"]})
    note("★ 注册表已写 registry.json（%d 个空间）· 跨空间边 %d 条"
         % (len(spaces), len(cross)))
    return 0


def cmd_cochange(args):
    """★ 共变查询：「我改了 A，通常还要一起改什么？」（confidence_ab）

    证据基础（都是外部一手来源，不是我的推测）：
      · Zimmermann et al., IEEE TSE 2005（ROSE）：lift 阈值 2，top-3 精度 70~90%
      · `ultra-fabric` code-map 研究 §10 实测：**共变 + AST 依赖** 的召回
        R@4K **0.132** vs 纯图 **0.056** —— 共变臂是图臂的 **2.4 倍** ✓
      ⚠ 但同一方法论明确写着【不适用】条件（原文）：
        「Tiny commit histories (< 100 commits) — statistics are too noisy.
          Wait for more history or fall back to structural coupling.」
      ⇒ 所以本命令**必须自报可靠性**，而不是让调用方自己去猜 ✗✓（同「口径」纪律）
    """
    root = os.path.abspath(args.root)
    commits, err = git_commits(root, args.commits)
    if commits is None:
        emit({"rec": "meta", "cmd": "cochange", "root": root, "ok": False,
              "error": err,
              "hint": "本工作区可能不是 git 仓库 / 没有 git / 没有历史。"
                      "★ 这【不代表】文件之间没有耦合 —— 只代表这条信号源不可用 ✗✓"})
        return 3

    file_cnt, pair_cnt, total = cochange_pairs(commits)
    reliable = total >= 100
    meta_row = {"rec": "meta", "cmd": "cochange", "root": root,
                "commits_mined": len(commits),
                "commits_with_2plus_files": total,
                "distinct_files": len(file_cnt),
                "pairs": len(pair_cnt),
                "reliable": reliable,
                "min_support": args.min_support, "min_lift": args.min_lift}
    if not reliable:
        meta_row["notice_unreliable"] = (
            "★ 统计【不可靠】：只挖到 %d 次有效提交（含≥2 个文件），低于 Zimmermann "
            "ROSE 建议的 100 次门槛。⇒ 共变统计噪声大，★ 只能当线索，不能当结论；"
            "请优先用 refs / chain 这些结构性信号 ✓" % total)
    emit(meta_row)
    if not reliable:
        note("★ 警告：只有 %d 次有效提交（<100），共变统计不可靠 —— 仅作线索，别当结论" % total)

    # ── 单文件查询：「改了 A 还要改谁」
    if args.paths:
        for q in args.paths:
            query = q.lower()
            cands = []
            for pair, co_commits in pair_cnt.items():
                first, second = pair
                from_first = query in first.lower()
                if not from_first and query not in second.lower():
                    continue
                metrics = cochange_metrics(pair, file_cnt, pair_cnt, total)
                if metrics is not None:
                    source, neighbor, confidence = orient_cochange(pair, metrics, from_first)
                    cands.append((source, neighbor, confidence, metrics, co_commits))
            cands.sort(key=lambda row: -row[2])
            # ★★ 2026-09-28（第 35 轮；由**目标24 的静默审计器**判为 `silent` 后修的**真缺陷**）：
            #   原先这里只给 `hits`（**截断前**的候选数），而数据行被 `cands[:args.top]` 截断 ⇒
            #   ★ 元数据里**没有任何字段**说明「这是被截断的」：
            #     调用方看到 `hits=48` 却只有 1 行，**无从判断**是截断、是过滤、还是别的 ✗✓
            #   （对照：本函数的**全局榜分支**有 `total_before_limit` / `truncated`
            #     ⇒ 同一条命令的两个分支**不一致**，属同族两处 ✗）
            #   ★ 修法：**只补出声** —— `hits` 的既有语义**一个字都不动**（仍是截断前的候选数）✗
            #   ★ 判据依据：`验收判据_第四期_目标25.md` C-1（出声且给两个数）
            #     / C-3（**数据行逐字节不变**）/ PC-4（`hits` 语义不变）✓
            _tot = len(cands)
            _shown = min(_tot, args.top)
            _meta = {"rec": "meta", "cmd": "cochange", "query": q,
                     "hits": _tot,                     # ★ 语义不变：截断**前**的候选数 ✗
                     "total_before_limit": _tot, "returned": _shown,
                     "truncated": _tot > _shown,
                     "metric": "confidence_ab（P(另一个改 | 这个改)）"}
            if _tot > _shown:
                _meta["notice_truncated"] = (
                    "★ 结果【不完整】：`%s` 共 **%d** 条共变候选，只显示前 **%d** 条"
                    "（--top %d）⇒ 要全量请加 `--top %d`。"
                    "★ 这不是「只有这么多」✗✓" % (q, _tot, _shown, args.top, _tot))
                note("★ cochange %s：【不完整】共 %d 条，只显示 %d 条（--top %d）"
                     "⇒ 加 --top %d 看全 ✗✓" % (q, _tot, _shown, args.top, _tot))
            emit(_meta)
            for source, neighbor, confidence, metrics, co_commits in cands[:args.top]:
                emit({"rec": "row", "if_change": source, "also_change": neighbor,
                      "confidence": round(confidence, 3), "lift": round(metrics["lift"], 3),
                      "support": round(metrics["support"], 4), "co_commits": co_commits})
        return 0

    # ── 全局榜：最强耦合
    rows = []
    for p in pair_cnt:
        m = cochange_metrics(p, file_cnt, pair_cnt, total)
        if m and m["support"] >= args.min_support and m["lift"] >= args.min_lift:
            rows.append((p, m))
    rows.sort(key=lambda x: -x[1]["lift"])
    total_rows = len(rows)
    rows = rows[:args.top]
    # ★ 不要复用 cover()：cochange 不读 .wsidx 索引，coverage 字段会全变 null（噪声）✗✓
    # ★ 2026-09-28（第 35 轮）：与单文件分支**对齐** —— 截断时补 `notice_truncated` + stderr 提示
    #   （原先这里**有** `truncated` 字段，但**没有人话提示** ⇒ 调用方得自己去读字段才知道 ✗✓
    #     判据 C-4：同一条命令的两个分支都要出声，不许只修被撞见的那一处）✗
    _gmeta = {"rec": "meta", "cmd": "cochange", "signal_source": "git log --name-only",
              "commits_mined": len(commits), "commits_with_2plus_files": total,
              "min_support": args.min_support, "min_lift": args.min_lift,
              "hits": len(rows), "total_before_limit": total_rows,
              "returned": len(rows),
              "truncated": total_rows > len(rows),
              "reliable": reliable}
    if total_rows > len(rows):
        _gmeta["notice_truncated"] = (
            "★ 结果【不完整】：全局榜合格共变对共 **%d** 条，只显示前 **%d** 条"
            "（--top %d）⇒ 要全量请加 `--top %d`。★ 这不是「只有这么多」✗✓"
            % (total_rows, len(rows), args.top, total_rows))
        note("★ cochange 全局榜：【不完整】共 %d 条，只显示 %d 条（--top %d）"
             "⇒ 加 --top %d 看全 ✗✓" % (total_rows, len(rows), args.top, total_rows))
    emit(_gmeta)
    # ★ 退化检测：如果所有上榜对的 lift 只有极少数几个不同取值，
    #   说明这个信号**没有区分度**（不是「弱」，是「没排序能力」）✗✓
    distinct_lift = len({round(m["lift"], 3) for _, m in rows})
    if rows and distinct_lift <= 2:
        emit({"rec": "row", "warning": "degenerate_signal",
              "distinct_lift_values": distinct_lift,
              "means": "★ 上榜对的 lift 只有 %d 个不同取值 ⇒ 共变这个信号在本仓库"
                       "【没有排序能力】（退化成「是否共现过」的集合，不是排名）。"
                       "★ 根因：提交数太少 ⇒ 共现 k 次时 lift 就是常数。"
                       "⇒ 不要用本榜的次序当重要度 ✗✓"
                       "（同族先例：ultra-fabric §11 记录的「依赖通道退化」）" % distinct_lift})
    for (a, b), m in rows:
        emit({"rec": "row", "a": a, "b": b,
              "lift": round(m["lift"], 3),
              "confidence_ab": round(m["confidence_ab"], 3),
              "confidence_ba": round(m["confidence_ba"], 3),
              "support": round(m["support"], 4),
              "co_commits": pair_cnt[(a, b)]})
    if not rows:
        note("★ 没有满足 support≥%.3f 且 lift≥%.1f 的耦合对。"
             "★ 这【不代表】文件之间没有耦合 —— 也可能只是历史太短 / 阈值太高 ✗✓"
             % (args.min_support, args.min_lift))
    return 0


# ══════════════════════════════════════════════════════════════════════
# index —— L0 注册表 + 跨空间边（Lattice 分层，P3）
# ══════════════════════════════════════════════════════════════════════
