"""Cross-space discovery, registry health, and name maps."""

import io
import json
import os

from wsidx_core.contracts import ARTIFACT_VERSION, EDGE_REQUIRED_FIELDS
from wsidx_core.freshness import baseline_integrity
from wsidx_core.generation_store import (
    current_index_dir, generation_id_at, has_manifest, is_sqlite_index, read_metadata, scan_manifest,
)
from wsidx_core.graph import RX_KFILE
from wsidx_core.text_reader import read_text
from wsidx_core.workspace_scan import SKIP_DIRS, is_directory_link


def discover_spaces(root):
    """发现「子空间」并 pin each active index directory once.

    ★ 为什么是「带自己的索引」而不是靠 .git / package.json 自动判定：
      实测某工作区下有 4 个各自独立的 MCP server、另一个目录有几十个
      评估批次 —— 名字上看不出边界（判据 §6 / 提案未答问题 q1）✗✓
      ⇒ 本工具**不猜边界**：谁建过索引谁就是空间。边界由人/调用方显式决定 ✓
        （与 P0「宁可不知道，也不要错误知道」一致）
    """
    out = []
    root_index = current_index_dir(root)
    if has_manifest(root_index):
        out.append((".", root, root_index))
    try:
        entries = sorted(os.listdir(root))
    except OSError:
        return out
    for d in entries:
        p = os.path.join(root, d)
        if d in SKIP_DIRS or is_directory_link(p) or not os.path.isdir(p):
            continue
        space_index = current_index_dir(p)
        if has_manifest(space_index):
            out.append((d, p, space_index))
    return out


def load_name_maps(space_path, index_path=None):
    """读一个空间的 manifest，产出 (basename->[路径], K编号->[路径])"""
    nm, km = {}, {}
    index = index_path or current_index_dir(space_path)
    if not has_manifest(index):
        return nm, km
    for r in scan_manifest(index):
        b = os.path.basename(r["path"])
        nm.setdefault(b.lower(), []).append(r["path"])
        mk = RX_KFILE.match(b)
        if mk:
            km.setdefault("K" + str(int(mk.group(1))), []).append(r["path"])
    return nm, km


def load_control_config(root):
    """★ Lattice 第三期 ②-3/②-4/②-6：读**可选的**控制面配置文件。

    `<root>/.wsidx.control.json`（纯 JSON，零依赖）—— 由**人/调用方**写，工具只**透传**。

    ★★ 为什么必须由人来写、工具绝不自己填（判据 ②-6）：
      路线图里写的 `Data / Evaluation / Research / Execution` 是**领域知识**，
      不是从目录结构能算出来的东西。工具一旦自己起名，就是**凭空造事实** ✗✓
      ⇒ 没写配置文件时，工具必须报 `declared: false`，**而不是**编一个默认值 ✓

    格式（全部可选）：
      {"spaces": {"<空间标签|相对路径>": {
          "role": "这个空间是什么（人写的说明）",
          "maintenance": {"rebuild": "on-change|manual", "note": "…"},
          "exposes": ["对外暴露的入口1", "…"],
          "depends_on": ["依赖的外部东西1", "…"]}}}
    """
    p = os.path.join(os.path.abspath(root), ".wsidx.control.json")
    if not os.path.isfile(p):
        return {}, p
    try:
        cfg = json.loads(read_text(p) or "{}") or {}
    except Exception as ex:
        # ★ 配置文件坏了**不许静默忽略** —— 那会让"人手写的领域知识"凭空消失 ✗✓
        return {"__error__": "配置文件解析失败：%s" % ex}, p
    if not isinstance(cfg, dict):
        return {"__error__": "配置根必须是 JSON 对象"}, p
    return cfg, p


def space_health(sp_path, snap, deep=False, index_path=None):
    """★ Lattice 第三期 ②-1/②-2：一个子空间的**多维健康状态**。

    ★ 为什么要它（本期的实测动机，两个"路线图没提但真实存在"的失效模式）：

      **失效模式 ① 注册表自身会陈旧** —— `snap` 是 `index build` 那一刻的快照，
      子索引后来重建了它**不会自动更新** ⇒ 上层拿到的"状态"是假的，
      而且**看起来完全正常**（字段齐全、格式合法）✗✓
      ⇒ 必须能自证「我相对子索引落后几代」✓

      **失效模式 ② 产物落后于工具 schema（有活样例）** ——
      实测某工作区的索引是**旧版工具**建的 ⇒ `generation=3`、
      **68771 条边 100% 缺 `evidence_class`** ✗✓
      ⇒ 必须报 `artifact_schema_ok`，否则控制面会**静默下发形状过期的数据** ✓
      （上期判据 ④-a「每条边都有 evidence_class」在它的盘上产物上其实是**失败**的）

    ★ 这个函数**只读 meta.json**（便宜、可每次调用）；深查边字段要显式 `--deep` ✓
    """
    pinned_index = index_path or current_index_dir(sp_path)
    try:
        cur = read_metadata(pinned_index) or {}
    except Exception as ex:
        return {"health": "broken-meta", "health_reason": "索引元数据解析失败：%s" % ex}

    cur_gen = cur.get("generation")
    snap_gen = snap.get("generation")
    snap_id = snap.get("generation_id")
    cov = cur.get("coverage") or {}
    integrity = baseline_integrity(cur)

    # ★ ②-1 产物 schema：以 `artifact_version` 为准（由**当前工具**写入）。
    #   缺这个字段 = 旧版工具建的 ⇒ 形状可能过期 ✓（这是实际发现的活样例）
    av = cur.get("artifact_version")
    schema_ok = (av == ARTIFACT_VERSION)
    # ★ 便宜的必备键检查（与 artifact_version 互补：版本对但键被人删了也能抓到）
    need = ("files", "edges", "evidence_class_counts", "edge_type_counts",
            "verification_states", "coverage")
    missing = sorted(k for k in need if k not in cur)

    flags = []
    if not schema_ok:
        flags.append("ARTIFACT_SCHEMA_STALE: artifact_version=%r，当前工具要求 %r "
                     "⇒ ★ 该空间的产物可能是**旧版形状**，新字段（如 evidence_class/edge_type）"
                     "可能整片缺失 ✗✓ ⇒ 重跑 `build --force`" % (av, ARTIFACT_VERSION))
    if missing:
        flags.append("ARTIFACT_KEYS_MISSING: meta.json 缺 %s" % missing)
    if integrity == "incomplete":
        flags.append("BASELINE_INCOMPLETE: ★ 建立该索引时扫描不完整或覆盖率分母未知；"
                     "有界探针未检出变化也不能把它判为健康 ✗✓")
    elif integrity == "unknown":
        flags.append("BASELINE_UNKNOWN: ★ 旧索引缺少完整性字段，不能证明基线完整 ✗✓")
    if cur_gen is None:
        flags.append("NO_GENERATION: 该空间 meta.json 没有 generation ⇒ 无法判代际")
    elif (snap_id is not None and snap_id != generation_id_at(pinned_index)) or (
            snap_gen is not None and cur_gen > snap_gen):
        flags.append("STALE_REGISTRY: ★ 注册表快照停在第 %s 代，子索引已经是第 %s 代 "
                     "⇒ 下面这些数（files/edges/coverage）**是旧的**，不许当当前状态用 ✗✓ "
                     "⇒ 重跑 `index build`" % (snap_gen, cur_gen))
    elif snap_gen is None:
        flags.append("REGISTRY_SNAPSHOT_NO_GEN: 注册表快照没记 generation（旧版写的）"
                     "⇒ 无法判断它是否落后 ✗")

    # ★ ②-1 深查（可选）：真去数每条边的字段，而不是信 meta 的计数键
    deep_checked = None
    if deep:
        deep_checked = _deep_edge_check(sp_path, index_path=pinned_index)
        if deep_checked.get("missing"):
            flags.append("EDGE_FIELDS_MISSING: ★ 深查 %d 条边，缺字段 %s "
                         "⇒ 产物形状与当前工具不符（重跑 `build --force`）✗✓"
                         % (deep_checked.get("lines"), deep_checked["missing"]))

    return {
        "health": "ok" if not flags else "attention",
        "health_flags": flags,
        "artifact_version": av,
        "artifact_schema_ok": schema_ok,
        "baseline_integrity": integrity,
        "meta_keys_missing": missing,
        "sub_index_generation": cur_gen,
        "registry_snapshot_generation": snap_gen,
        "generation_lag": (cur_gen - snap_gen) if (cur_gen is not None and snap_gen is not None) else None,
        "coverage_ratio_now": cov.get("coverage_ratio"),
        "coverage_ratio_snapshot": snap.get("coverage_ratio"),
        "files_now": cur.get("files"),
        "edges_now": cur.get("edges"),
        # ★ 快照与现状不一致 ⇒ 明确标出来（这正是"摘要会脱节"的直接证据）
        "snapshot_matches_now": (snap.get("files") == cur.get("files")
                                 and snap.get("edges") == cur.get("edges")),
        "deep": deep_checked,
    }


def _deep_edge_check(sp_path, index_path=None):
    """★ ②-1 深查（`--deep`）：**真去数**每一条边有没有当前 schema 声明的字段。

    ★ 为什么默认关：它是**全量扫描** edges.jsonl（火炬 31.9 MB），
      而 `index list` 是控制面的**高频**调用 ⇒ 默认必须是便宜的 meta 检查 ✓
    ★ 为什么仍然要做：meta 检查是**代理指标**（"工具有没有写那个计数键"），
      **不是**「盘上每条边真的有那个字段」——
      实测活样例就是"旧产物 100% 缺字段"，而它的 meta 里**也没有**那个计数键，
      两条路都能抓到；但若有人手工改过 edges.jsonl，**只有深查能抓** ✗✓
    """
    index = index_path or current_index_dir(sp_path)
    res = {"lines": 0, "missing": {}, "required": list(EDGE_REQUIRED_FIELDS)}
    if is_sqlite_index(index):
        for edge in index.edges():
            res["lines"] += 1
            for key in EDGE_REQUIRED_FIELDS:
                if key not in edge:
                    res["missing"][key] = res["missing"].get(key, 0) + 1
        return res
    ep = os.path.join(index, "edges.jsonl")
    if not os.path.isfile(ep):
        res["error"] = "没有 edges.jsonl"
        return res
    for line in io.open(ep, encoding="utf-8-sig"):
        line = line.strip()
        if not line:
            continue
        res["lines"] += 1
        try:
            e = json.loads(line)
        except Exception:
            res["missing"]["<无法解析的整行>"] = res["missing"].get("<无法解析的整行>", 0) + 1
            continue
        for k in EDGE_REQUIRED_FIELDS:
            if k not in e:
                res["missing"][k] = res["missing"].get(k, 0) + 1
    return res
