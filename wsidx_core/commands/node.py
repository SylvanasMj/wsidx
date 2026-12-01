"""Node commands: node view and node type rules."""

import os

from wsidx_core.channels import load_node_candidates
from wsidx_core.content_profile import BINARY_EXT, HEAD_CAP_MB, node_type_of
from wsidx_core.contracts import NODE_CHANNEL_FILES, NODE_TYPES, NODE_TYPES_NEEDS_SEMANTICS
from wsidx_core.lookup import resolve_candidates
from wsidx_core.report import cover, emit, note
from wsidx_core.store import load_index
from wsidx_core.commands.common import read_stdin_paths


def cmd_node(args):
    """★ 判据 §3：把「文件」升级为**节点对象**（但**不**把节点等同于知识）。

    输出形状（判据 ③-1）：
        {id, type, source, evidence, lifecycle, derived_from, derive_rule, ...}

    ★ 三条不许破的（判据 ③-2/③-4/③-5）：
      · 每个节点都能回溯到 **具体文件 + 具体规则** ；
      · **永不**产出 concept/decision/constraint ；
      · 证据要么指向一手证据（文件的 sha1 / 边 的 snippet+token_offset），
        要么**显式**标 `evidence_status: "none"` + 原因 —— 不许"空着但照样存在"✗✓
      · ★★ 2026-09-27（第四期 P4 · 判据 `目标22`）**给上面第三条加限定** ——
        原文「**永不**产出 concept/decision/constraint」**仍然成立**，但必须读作
        「**本工具不推导**它们」。它们**可以**作为**外部主张**被**回显**，两条通道：
        · 候选层 `node_candidates.jsonl`（`--with-candidates`）⇒ 该行 `type` **恒为 None**，
          主张只落在 `proposed_type`，`status` 恒 `unverified`；
        · 确认层 `node_confirmed.jsonl`（`--with-confirmed`）⇒ `type` 取文件值，但
          `tool_verified` **恒 false** ⇒ 工具**不替人的确认背书**（「来源已记录」≠「已确认」）。
        ★ 两类**默认都不读**（判据 N-2：不传开关时本命令输出**逐字节不变**）；
        ★ 工具**从不写入**这两个文件（判据 N-1）✗✓
    """
    root = os.path.abspath(args.root)
    idx = load_index(args, need_edges=False)
    if not idx:
        return 2
    man, _, meta = idx
    by_path = {r["path"]: r for r in man}

    # ── 选目标：给了路径就按路径；否则按 --type 枚举（有上限、会报截断）✓
    targets = []
    queries = read_stdin_paths(args) if args.paths else None
    if queries is not None:
        for q in queries:
            match = resolve_candidates(man, q)
            if match["path"]:
                targets.append(match["path"])
            elif match["ambiguous"]:
                emit({"rec": "row", "id": None, "query": q, "resolved": None, "type": None,
                      "ambiguous": True, "candidates": match["candidates"], "lifecycle": "unresolved",
                      "evidence_status": "none", "evidence_none_reason": "请指定候选项的工作区相对路径。"})
            else:
                # ★ 解析不到也要**出声**：它就是"不在索引里"，不是"不存在"✗✓
                emit({"rec": "row", "id": None, "query": q, "resolved": None,
                      "type": None, "evidence_status": "none",
                      "evidence_none_reason": "★ 该查询在索引里**解析不到**任何文件 ⇒ "
                                              "无法建节点。★ 这【不等于】文件不存在 —— "
                                              "可能被排除规则挡在索引外，或名字写法不同 ✗✓",
                      "lifecycle": "unresolved"})
    else:
        for r in man:
            t, _ = node_type_of(r["path"])
            if (not args.type) or t == args.type:
                targets.append(r["path"])
        _tot = len(targets)
        if args.type and args.limit and _tot > args.limit:
            targets = targets[:args.limit]
            note("★ 类型 %s 命中 %d 个节点，只显示前 %d 个（--limit）" % (args.type, _tot, args.limit))

    # ── 生命周期（判据 ③-6）：**只用确定性信号** ——
    #   manifest 成员性 + os.path.isfile ⇒ 四态。
    #   ★ 刻意**没有**"过时/废弃"这类值 —— 那需要语义判断 ✗✓
    for p in targets:
        in_man = p in by_path
        on_disk = os.path.isfile(os.path.join(root, p.replace("/", os.sep)))
        if in_man and on_disk:
            life = "indexed"
        elif in_man and not on_disk:
            life = "missing"
        elif (not in_man) and on_disk:
            life = "on-disk-not-indexed"
        else:
            life = "unknown"
        t, rule = node_type_of(p)
        rec_r = by_path.get(p) or {}
        sha = rec_r.get("sha1")
        # ★★ 2026-09-27 修的**真缺陷**：首版把"没有 sha1"一律写成
        #   「该文件不在 manifest 里」—— ★ **那是我脑补的原因，而且自相矛盾**：
        #     同一行输出里 `lifecycle` 明明写着 `indexed`（= 在 manifest 里）✗✓
        #   ⇒ 实测真相：**缺 sha1 的有 2114/5665 = 37.32%**，全是二进制/未读正文类 ✗
        #   ⇒ 真正的原因是 build 里那条判据（`size <= HEAD_CAP_MB` 且 `ext ∉ BINARY_EXT`
        #     且 `read_text` 成功），**三种情况必须分开说** ✗✓
        #   ★ 教训：**原因必须从"实际是哪一条判据没过"推出来，不许写一句听起来合理的** ✗
        if sha:
            ev = {"kind": "sha1", "sha1": sha}
            ev_status, ev_reason = "present", None
        else:
            if not in_man:
                ev_reason = ("★ 该文件**不在 manifest 里** ⇒ 本索引没有它的一手证据。"
                             "★ 这【不等于】文件不存在 ✗✓")
            elif (rec_r.get("ext") or "").lower() in BINARY_EXT:
                ev_reason = ("★ 扩展名 `%s` 属**二进制类** ⇒ build **不读它的正文** ⇒ "
                             "不产出内容哈希。★ 这是**设计**（不把二进制当文本读），"
                             "不是文件有问题 ✗✓" % rec_r.get("ext"))
            elif (rec_r.get("size") or 0) > HEAD_CAP_MB * 1024 * 1024:
                ev_reason = ("体积 %d 字节超过摘要上限 %s MB。该文件缺少摘要哈希。"
                             % (rec_r.get("size") or 0, HEAD_CAP_MB))
            else:
                ev_reason = ("★ 文件在 manifest 里、体积也未超限，但 build **读正文失败**"
                             "（read_text 返回 None，多为编码/IO 问题）⇒ 无内容哈希 ✗")
            ev = {"kind": "none", "reason": ev_reason}
            ev_status = "none"
        emit({"rec": "row",
              "id": "%s:%s" % (t, p),          # ★ 视图 id ≠ 载体路径（路线图原话）✓
              "type": t,
              "source": p,                     # ← 载体（文件）仍然是 source
              "derived_from": [p],             # ★ 判据 ③-2：可回溯到**具体文件** ✓
              "derive_rule": rule,             # ★ 判据 ③-2：可回溯到**具体规则** ✓
              "evidence": ev,
              "evidence_status": ev_status,
              "evidence_none_reason": ev_reason,
              "lifecycle": life,
              "lifecycle_basis": "manifest 成员性 + os.path.isfile（★ 确定性信号，"
                                 "**不含**任何「过时/废弃」这类语义判断）",
              "size": rec_r.get("size"), "ext": rec_r.get("ext"),
              "kind": rec_r.get("kind"), "lines": rec_r.get("lines")})

    # ══ ★★ 判据 N-1/N-2/N-3/N-9：节点**语义**通道 —— 默认不读，且**只读不写** ══
    #   ★ 工具**从不**创建/写入这两个文件（判据 N-1）：这段代码里只有 `io.open(..., "r")`，
    #     全文件也搜不到以这两名字 `"w"` 打开的语句 ✗
    #   ★★ 判据 N-2 是**逐字节**的：未传开关时，下面**一个多余的键都不许加** ——
    #     连 meta 里都不许出现 `node_candidate_diag` 这种键，否则默认输出就变了 ✗✓
    _sem_rows = 0
    _sem_extra = {}
    _sem_forms = []
    _explicit_semantic = False
    _sem_notice = None
    for _mode, _flag in (("candidate", "with_candidates"), ("confirmed", "with_confirmed")):
        if not getattr(args, _flag, False):
            continue          # ★ 默认路径：**什么都不做、什么都不加**（判据 N-2）✗
        _explicit_semantic = True
        _d = {}
        _rows = load_node_candidates(root, _mode, _d)
        _sem_forms.append(NODE_CHANNEL_FILES[_mode])
        # ── 目标过滤：与确定性行**同一套**解析（resolve ⇒ manifest 成员性 + 归一化）✓
        _tset = set(targets)
        _qset = set(queries) if queries is not None else None
        _keep = []
        for _c in _rows:
            match = resolve_candidates(man, _c["path"])
            _c["resolved"] = match["path"]
            if match["ambiguous"]:
                _c["candidates"] = match["candidates"]
            if _qset is not None:
                # ★ 显式问了这个路径就出：即便它**解析不到**（幽灵路径也要看得见，判据 N-7）✗
                if (_c["resolved"] and _c["resolved"] in _tset) or (_c["path"] in _qset):
                    pass
                else:
                    continue
            elif args.type:
                _tv = _c["type"] if _mode == "confirmed" else _c["proposed_type"]
                if _tv != args.type:
                    continue
            _keep.append(_c)
        _d["emitted"] = len(_keep)
        _d["read"] = True
        _sem_rows += len(_keep)
        _sem_extra["node_%s_diag" % _mode] = _d
        # ── 出声（判据 N-6）：坏行**跳过是对的**，沉默是错的 ✗
        if _d.get("malformed") or _d.get("missing_path") or _d.get("bad_type"):
            note("★ `%s` 里有**被跳过/降级**的行 —— 非法 JSON %s · 缺 path %s · 类型越域 %s。"
                 "★ 跳过是对的，但**你不该看不到它**：请修这些行，否则它们提的主张"
                 "**永远不会出现在任何结果里** ✗✓"
                 % (NODE_CHANNEL_FILES[_mode], _d.get("malformed"), _d.get("missing_path"),
                    _d.get("bad_type")))
        if _mode == "confirmed":
            _sem_extra["node_confirmed_boundary"] = (
                "★★ 工具**没有验证** `node_confirmed.jsonl` 里的任何一条确认 —— "
                "它只把文件里的来源**原样回显**（`confirmed_by`/`confirmed_at`；"
                "文件**未提供**时显式为 null，那是「来源未提供」而**不是**「无需来源」）。"
                "★★ 「来源已记录」**不等于**「已确认」 ✗✓")

        for _c in _keep:
            _rp = _c["resolved"]
            _plife = _rp or _c["path"]
            _in_man = bool(_rp)
            _on_disk = os.path.isfile(os.path.join(root, _plife.replace("/", os.sep)))
            # ★ 生命周期口径与确定性行**完全一致**（只用确定性信号）⇒ 两者可直接对比 ✓
            if _in_man and _on_disk:
                _life = "indexed"
            elif _in_man and not _on_disk:
                _life = "missing"
            elif (not _in_man) and _on_disk:
                _life = "on-disk-not-indexed"
            else:
                _life = "unresolved"
            _rec_r = by_path.get(_rp) or {}
            _sha = _rec_r.get("sha1")
            if _c.get("candidates"):
                _life = "unresolved"
                _none_reason = "主张中的路径有多个候选项，尚未确定对应文件。"
            elif _in_man:
                _none_reason = (
                    "★ **这条语义主张本身没有一手证据**：`type`/`proposed_type` 是**外部主张**，"
                    "工具无法从文件内容确定性推出它（判据 ③-4）。"
                    "★ 载体文件的一手证据另见 `carrier_evidence` —— 那是**文件**的证据，"
                    "**不是**这条主张的证据 ✗✓")
            else:
                _none_reason = (
                    "★ 两件事一起说清：① 这条语义主张没有一手证据（同左）；"
                    "② 该路径**不在 manifest 里** ⇒ 本索引**没有**它的任何一手证据。"
                    "★ 这【不等于】文件不存在 —— 可能被排除规则挡在索引外，"
                    "或名字写法不同 ✗✓")
            if _mode == "confirmed":
                _cb = {"confirmed_by": _c["confirmed_by"], "confirmed_at": _c["confirmed_at"],
                       "means": "★ 工具**没有验证**这条确认（它无从验证）；"
                                "`tool_verified` 恒 false ⇒ 「来源已记录」≠「已确认」✗✓"}
                if not _c["confirmed_by"]:
                    _cb["missing_reason"] = (
                        "★ 文件**未提供** `confirmed_by` ⇒ 这条确认**没有可追溯的人**。"
                        "工具照实说「未提供」，**不**替它补一个听起来合理的来源 ✗✓")
            else:
                _cb = None
            emit({"rec": "row",
                  # ★ 候选/确认行**不给视图 id**：id 的形状是 `<type>:<path>`，
                  #   而候选的 type 恒为 None ⇒ 硬凑一个 id 会**看起来像**确定性节点 ✗
                  "id": None,
                  "id_reason": "★ 见上：语义通道的行**不给视图 id**（`type` 恒 None 时"
                               "凑不出 `<type>:<path>`）✗✓",
                  "path": _c["path"], "resolved": _rp,
                  **({"ambiguous": True, "candidates": _c["candidates"]} if _c.get("candidates") else {}),
                  "type": _c["type"], "proposed_type": _c["proposed_type"],
                  "proposed_type_reason": _c["proposed_type_reason"],
                  "status": _c["status"], "verification_state": _c["verification_state"],
                  "channel": _c["channel"], "source": _c["source"],
                  "derived_from": [_plife],
                  "derive_rule": _c["derive_rule"],
                  "tool_verified": _c["tool_verified"],
                  "tool_verified_reason": _c["tool_verified_reason"],
                  "ignored_claims": _c["ignored_claims"],
                  "confirmation_basis": _cb,
                  "evidence": {"kind": "none", "reason": _none_reason},
                  "evidence_status": "none",
                  "evidence_none_reason": _none_reason,
                  "carrier_evidence": ({"kind": "sha1", "sha1": _sha, "path": _rp}
                                       if _sha else None),
                  "lifecycle": _life,
                  "lifecycle_basis": "★ 与确定性节点**同一口径**：manifest 成员性 + "
                                     "os.path.isfile（确定性信号，**不含**语义判断）✗",
                  "size": _rec_r.get("size"), "ext": _rec_r.get("ext"),
                  "kind": _rec_r.get("kind"), "lines": _rec_r.get("lines"),
                  "src_line": _c["src_line"], "producer": _c["producer"],
                  "confidence": _c["confidence"], "note": _c["note"]})

    # ── 判据 N-8：语义类型**问得到**，且 0 命中必须说清是**结构性**的 ✗
    if args.type in NODE_TYPES_NEEDS_SEMANTICS and not _explicit_semantic:
        _sem_notice = (
            "★ 类型 `%s` **不属于**由路径/扩展名确定性可判定的 8 类（%s）—— "
            "判定它要读懂句子 ⇒ `NODE_TYPE_RULES` **永不产出**它（判据 ③-4）。"
            "它**只能**来自语义通道：`node_candidates.jsonl`（`--with-candidates`）"
            "或 `node_confirmed.jsonl`（`--with-confirmed`）。"
            "★ 本次**两个通道都没读** ⇒ **0 命中是结构性的**"
            "（**不是**「工作区里不存在 `%s` 节点」）✗✓"
            % (args.type, " ".join(NODE_TYPES), args.type))

    _extra = {"requested": len(queries) if queries is not None else None,
                "type_filter": args.type, "returned": len(targets),
                "node_types": list(NODE_TYPES),
                "never_produced": list(NODE_TYPES_NEEDS_SEMANTICS),
                "notice": "★ `type` 只由**路径 + 扩展名**判定（规则写死在 NODE_TYPE_RULES，"
                          "顺序即优先级）⇒ 同一个路径重算必然得到同一个类型 ✓。"
                          "★ `concept`/`decision`/`constraint` **永不产出**（需要语义）✗✓。"
                          "★ 非 file 类型都是**对文件的视图**，"
                          "`derived_from` + `derive_rule` 保证可回溯 ✗"}
    # ★★ 判据 N-2：**只有显式读了语义通道**才追加键 ——
    #   默认路径下一律不加（连一个键都不加），保证默认输出**逐字节不变** ✗✓
    if _explicit_semantic:
        _extra["returned"] = len(targets) + _sem_rows
        _extra["deterministic_rows_returned"] = len(targets)
        _extra["semantic_rows_returned"] = _sem_rows
        _extra["never_derived"] = list(NODE_TYPES_NEEDS_SEMANTICS)
        _extra["never_derived_note"] = (
            "★ 本工具**永不推导**这三个类型（判据 ③-4）—— 判定它们要读懂句子；"
            "本次它们**只是**从候选/确认文件**回显**出来的**外部主张**（都带 "
            "`status` 与 `tool_verified:false`）⇒ `never_produced` 这个键名在本次读数里"
            "应读作「**不由工具推导产出**」，**不是**「绝对值不存在」✗✓")
        _extra.update(_sem_extra)
    if _sem_notice:
        # ★ 更正后的判据 N-8：**两处都要有**（`cover()` 在 hits==0 时会覆盖 `notice`）✗
        _extra["notice_semantic_zero"] = _sem_notice
        note(_sem_notice)
    emit(cover(meta, "node", ["manifest.jsonl"] + _sem_forms,
               len(targets) + _sem_rows, _extra, man=man))
    return 0
