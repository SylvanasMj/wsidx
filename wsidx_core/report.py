"""Output reporting: JSONL emit, stderr notes, and coverage/freshness meta lines."""

import json
import os
import sys
import time
from contextlib import contextmanager
from contextvars import ContextVar

from wsidx_core.contracts import ARTIFACT_VERSION, INDEX_DIRNAME
from wsidx_core.filesystem_paths import display_path
from wsidx_core.freshness import baseline_integrity, relation_rule_status, staleness_probe


_RECORDS = ContextVar("wsidx_report_records", default=None)


@contextmanager
def collect_records():
    """Collect only this call's structured output, including nested queries."""
    records = []
    token = _RECORDS.set(records)
    try:
        yield records
    finally:
        _RECORDS.reset(token)


def emit(obj):
    """Send structured output to the current collector or the CLI."""
    records = _RECORDS.get()
    if records is None:
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    else:
        records.append(obj)


def note(msg):
    sys.stderr.write(str(msg) + "\n")


def cover(meta, cmd, forms, hits, extra=None, total=None, man=None):
    """★ 口径行。★ 2026-09-27 加 total：把「被截断」变成显式事实。
    ★ 2026-09-27 加 man：调用方把**已读进内存的清单**传进来，
      供陈旧探针挑 top-N 用 —— 避免探针重读整个 manifest（实测那是 21ms 的固定成本）✓

    为什么必须加（实测证据，不是推测）：
      GitHub `DeusData/codebase-memory-mcp` issue #1382 —— 图查询默认分页 50，
      agent 常常不翻页，于是把「部分」当「全部」上报。
      **实测召回从 0.723 崩到 0.525**（同模型同任务，仅差在有没有翻页）。
      原文：「结果是**自信但不完整**的，这比嘈杂的结果更难被察觉」✗✓
    ⇒ 教训与「0 命中 ≠ 不存在」同族：★ **不完整 ≠ 完整，且必须显式说** ✓
    """
    c = dict(meta.get("coverage", {}))
    integrity = baseline_integrity(meta)
    o = {"rec": "meta", "cmd": cmd, "index": INDEX_DIRNAME + "/",
         "built_at": meta.get("built_at"),
         "generation": meta.get("generation"),
         "files_indexed": meta.get("files"),
         "excluded_files": c.get("excluded_files"),
         "coverage_ratio": c.get("coverage_ratio"),
          "baseline_integrity": integrity,
         "searched_forms": forms, "hits": hits,
         "coverage": {k: c.get(k) for k in
                      ("forms", "content_size_cap_mb", "ignore_patterns",
                       "skipped_dirs_builtin", "excluded_dirs", "over_cap_not_read",
                       "coverage_ratio_state", "scan_complete", "enumeration_errors",
                       "file_stat_errors", "content_scan_errors", "fingerprint_errors",
                       "excluded_count_errors", "directory_links_not_followed",
                       "exclusion_counts", "excluded_path_counts",
                       "exclusion_samples")}}
    if "analysis_profile" in meta:
        o["analysis_profile"] = meta["analysis_profile"]
        o.update(relation_rule_status(meta))
    for key in ("inventory_complete", "document_content", "python_import_errors"):
        if key in c:
            o["coverage"][key] = c[key]

    # ★ P4：陈旧检测（判据 §4 ⑤-b/⑤-c）
    #   · index_age_seconds 免费（built_at_epoch 相减）✓
    #   · 有界探针默认开启；一旦检出已变文件 ⇒ **确定陈旧** ⇒ 强制带 STALE_INDEX 提示 ✓
    #   · 未检出时**不**声称新鲜，只写「未检出变化」✓（P0 纪律）
    ep = meta.get("built_at_epoch")
    if isinstance(ep, int):
        o["index_age_seconds"] = int(time.time()) - ep
    _root = getattr(meta, "root", None) or meta.get("_current_root") or meta.get("root")
    _hint = meta.get("root") or meta.get("root_hint")
    if _hint and _root and display_path(os.path.abspath(_hint)) != display_path(os.path.abspath(_root)):
        o["root_hint"] = _hint
        o["notice_root_relocated"] = (
            "★ 索引的 root_hint=%r 与本次 --root=%r 不一致 ⇒ 陈旧探针以本次 --root 为准；"
                      "这通常表示目录被复制/迁移，不是错误 ✗✓" % (_hint, display_path(_root)))
    if _root and os.path.isdir(_root):
        try:
            st = staleness_probe(_root, meta, man, index_path=(getattr(meta, "index_dir", None) or meta.get("_index_dir")))
            o["stale_probe"] = {"checked": st["checked"], "changed": st["changed"],
                                "unknown": st["unknown"], "state": st["state"],
                                "probe": st["probe"], "verdict": st["verdict"]}
            if st["stale"]:
                o["stale"] = True
                o["notice_stale"] = (
                    "★ STALE_INDEX：本索引（第 %s 代，建于 %s）**早于工作区最新改动** —— "
                    "已检出 %d 个文件在索引建立后被改动。"
                    "⇒ 下面 hits **可能不是当前的真相**，不得当最新事实使用；"
                    "请先重跑 build 再下结论 ✗✓"
                    % (meta.get("generation"), meta.get("built_at"), st["changed"]))
            elif st["state"] == "unknown":
                o["stale"] = None
                o["notice_stale"] = ("★ 陈旧状态未知：抽样中 %d 个文件缺少可核验内容指纹。"
                                      "本结果不能证明索引一致或最新 ✗✓" % st["unknown"])
            else:
                o["stale"] = False
        except Exception as exc:
            # ★ 探针自身出错时**不许**静默当成"新鲜" ⇒ 显式报告探针失败 ✓
            o["stale"] = None
            o["stale_probe"] = {"error": "%s: %s" % (type(exc).__name__, exc),
                                "verdict": "★ 探针执行失败 ⇒ **无法判断**是否陈旧（不是「新鲜」）✗✓"}
    if extra:
        o.update(extra)
    # ★ 2026-09-27 加：覆盖率低时必须显式警告。
    #   某大型工作区实测：覆盖率只有 4.4%（索引 7312 / 磁盘 165719），
    #   而 `find README.md` 报 9 份、真值 3227 份 —— 差 358 倍 ✗✓
    #   ⇒ 「索引里没有」和「真的没有」是两件事，必须让调用方看见 ✓
    ratio = c.get("coverage_ratio")
    # ★ 阈值 0.95 的依据（2026-09-27 补，原先是无依据魔数）：
    #   排除项是 VCS / 缓存 / 依赖目录；**正常项目**排除后覆盖率应接近 1
    #   —— 另一个工作区为 85.1%（排除 995/6660），已属偏低；
    #   前一个工作区为 4.4%（排除 158404/165720），是典型被 node_modules 淹没的情况。
    #   取 0.95 ⇒ 连 85% 也会告警，宁可吵一点，也不让调用方误以为 hits 是全盘真值 ✓
    if integrity != "complete":
        o["baseline_integrity_notice"] = (
            "★ 基线完整性=%s（scan_complete=%r, coverage_ratio_state=%r）；"
            "本结果只能说明被索引部分的查询结果，不能据此认定整个空间没有其他匹配項 ✗✓"
            % (integrity, c.get("scan_complete"), c.get("coverage_ratio_state")))
    if isinstance(ratio, (int, float)) and ratio < 0.95:
        # ★ 2026-09-27 修：原文案写死了「实测本工作区 find README.md 报 9 份、真值 3227 份」，
        #   但那是**特定工作区**的数字 ⇒ 在别的工作区里就成了**张冠李戴的假信息** ✗✓
        #   ⇒ 一律用【当前工作区自己的】数字，不引用别处的例子 ✓
        o["notice_coverage"] = (
            "★ 覆盖率 %.1f%%：本索引收录 %s 个文件，另有 %s 个文件因排除规则未收录"
            "（共 %s 个，排除目录 %s 个）。"
            "⇒ 上面 hits 只是【索引内的命中数】，不是全盘真值。"
            "★ 要确认真值：读 coverage.excluded_dir_samples 看排除了什么，"
            "或用古法全盘扫一次对拍 ✗✓"
            % (100.0 * ratio, meta.get("files"), c.get("excluded_files"),
               c.get("seen_files_total"), c.get("excluded_dirs")))
    # ★★ 2026-09-27（Phase 4 第 14 轮）：**产物形状陈旧**必须显式出声
    #   实测现场（原始输出见对应验收判据）：
    #     · `meta.artifact_version = None`（当前工具要求 3）
    #     · **全部 68771 条边**的 `evidence_class = null`
    #     · ⇒ `cmd_focus` 判 must_check 用的是
    #         `str(e.get("evidence_class") or "C-bare").startswith(("A", "B"))`
    #       ⇒ 走 `or "C-bare"` ⇒ **永远不是 A / B 级** ⇒ **must_check 结构上恒为空** ✗✓
    #     · 而 `index list` **报了** ARTIFACT_SCHEMA_STALE，`focus` 却**一句不说** ✗
    #   ⇒ 调用方看到空 must_check，极易读成「没有必须先看的」，
    #     真相却是「**这份产物根本没有这个字段**」—— 正是本项目最忌的**静默的自信不完整结果** ✗
    #   ★ 只加「说明」，**不改取值逻辑**（判据 §2 的「不动」）✓
    av = meta.get("artifact_version")
    o["artifact_version"] = av
    o["artifact_version_ok"] = (av == ARTIFACT_VERSION)
    if not o["artifact_version_ok"]:
        o["notice_artifact_schema_stale"] = (
            "★ 产物**形状陈旧**：本索引的 `artifact_version` = %s，当前工具要求 %d ⇒ "
            "新字段（如 `evidence_class` / `edge_type`）**可能整片缺失** ✗✓ "
            "★ 后果说白：依赖这些字段的判断会**静默退化** —— 例如 `focus` 的 `must_check` "
            "判据是「`evidence_class` 以 A / B 开头且 verified」，字段缺失时它**恒为空**，"
            "而空的 `must_check` **不等于**「没有必须先看的」✗✓ "
            "⇒ 先重跑 `build --force` 再下结论。★ 本提示**不**自动重建产物。"
            % (av, ARTIFACT_VERSION))
    # ★ 截断必须显式（JSON 字段 + 人可读文本，两道都给 ✓）
    if total is not None:
        o["total_before_limit"] = total
        if total > hits:
            o["truncated"] = True
            o["notice_truncated"] = (
                "★ 结果【不完整】：共有 %d 条，只显示 %d 条（--limit 截断）。"
                "★ 这不是全部 ⇒ 不要据此当完整答案；请提高 --limit，"
                "或改用更精确的查询缩小范围。" % (total, hits))
        else:
            o["truncated"] = False
    if hits == 0:
        o["notice"] = ("★ 0 命中 ≠ 不存在。本次只在 %s 里、以 %s 形式查过；"
                       "未查：正文全文 / 别名与口语指代 / 被排除目录 / 超限大文件。"
                       "⇒ 禁止据此下否定结论（错题库 12-工具.md:2427）" % (o["index"], forms))
    return o
