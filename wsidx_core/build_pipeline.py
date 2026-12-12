"""Build pipeline: workspace scan, manifest, edge extraction, resolution, publish."""

import os
import posixpath
import time
from collections import Counter
from dataclasses import dataclass
from functools import cache, partial
from itertools import chain

from wsidx_core.contracts import ARTIFACT_VERSION, IGNORE_FILE, INDEX_DIRNAME, SCHEMA, SUBMODULE_CANDIDATE
from wsidx_core.content_profile import BINARY_EXT, HEAD_CAP_MB, add_plain_summary, manifest_record, summarize
from wsidx_core.content_readers import AnalysisModules, CONTENT_MODULES, record_content_state
from wsidx_core.execution import DEFAULT_EXECUTION, execution_for, ordered_batches
from wsidx_core.file_fingerprint import file_matches_record, raw_fingerprint
from wsidx_core.filesystem_paths import display_path, long_path, workspace_path
from wsidx_core.generation_store import (
    close_index_reads, current_index_dir, index_read_scope, load_prev_generation, load_prev_relations,
    next_generation_number, publish_build_generation, publish_sqlite_generation, read_manifest, sqlite_database_at,
)
from wsidx_core.graph import (
    RESOLVED_PATH_EVIDENCE, edge_type_of, evidence_class_of, name_maps_of, relation_counts, scope_distance, score_relations,
)
from wsidx_core.markdown_links import document_context
from wsidx_core.references import MARKDOWN_EXTENSIONS, REVISION as REFERENCE_REVISION, references_at
from wsidx_core.report import emit, note
from wsidx_core.text_reader import read_text
from wsidx_core.workspace_scan import SKIP_DIRS, load_ignore, walk


SNIPPET_PAD = 60
PANEL_ANCHOR_REVISION = 2

def analysis_profile(content_cap_mb, modules, boundaries=(), panel_anchors=False, *, root=None):
    profile = {
        "reference_revision": REFERENCE_REVISION,
        "content_cap_mb": content_cap_mb,
        "modules": modules.states,
    }
    python = modules.enabled.get("python-imports")
    if root is not None and python:
        from wsidx_core.panels import registered_workspace_path
        profile.update(python.package_profile(workspace_path(root), registered_workspace_path(root)))
    if boundaries:
        profile["panel_boundaries"] = list(boundaries)
    if boundaries or panel_anchors:
        profile["panel_anchor_revision"] = PANEL_ANCHOR_REVISION
    return profile


def scan_workspace(root, patterns, boundaries=()):
    diagnostics = {}
    files, skipped, skipped_files, skipped_capped, tool_artifact_files = walk(
        root, patterns, diagnostics=diagnostics, panel_boundaries=boundaries)
    return {"files": files, "skipped": skipped, "skipped_files": skipped_files,
            "skipped_capped": skipped_capped, "tool_artifact_files": tool_artifact_files,
            "diagnostics": diagnostics, "ignore_patterns": patterns}


def _manifest_batch(files, cap, previous_records):
    manifest = []
    content_cap_hit = []
    unchanged = set()
    file_stat_errors = []
    fingerprint_errors = []
    for rel, ap in files:
        try:
            st = os.stat(ap)
        except OSError as exc:
            file_stat_errors.append({"path": rel, "errno": getattr(exc, "errno", None),
                                     "error": str(exc)})
            continue
        rec = manifest_record(rel, st)
        ext = rec["ext"]
        pr = previous_records.get(rel) if previous_records is not None else None
        if pr and pr.get("kind") == rec["kind"] and file_matches_record(ap, pr):
            # ★ 复用上一代记录 ⇒ **跳过读正文**（这是增量的主要收益来源）✓
            for fld in ("head", "lines", "sha1", "fingerprint", "content_state", "content_errors",
                        "python_import_error"):
                if fld in pr:
                    rec[fld] = pr[fld]
            unchanged.add(rel)
            manifest.append(rec)
            if st.st_size > cap and ext not in BINARY_EXT:
                content_cap_hit.append(rel)
            continue
        # 摘要只对小文本文件做（成本控制，且口径里声明 ✓）
        if (st.st_size <= HEAD_CAP_MB * 1024 * 1024
                and ext not in BINARY_EXT and ext not in CONTENT_MODULES):
            add_plain_summary(rec, read_text(ap))
        # Raw bytes fingerprint closes the same-size + restored-mtime hole for
        # every small file, including opaque/binary files, while preserving the existing large-file budget.
        if st.st_size <= cap:
            rec["fingerprint"] = raw_fingerprint(ap, cap, size_hint=st.st_size)
            if rec["fingerprint"] is None:
                fingerprint_errors.append({"path": rel, "error": "raw byte fingerprint unavailable"})
        manifest.append(rec)
        if st.st_size > cap and ext not in BINARY_EXT:
            content_cap_hit.append(rel)

    return {"manifest": manifest, "content_cap_hit": content_cap_hit,
            "unchanged": unchanged, "file_stat_errors": file_stat_errors,
            "fingerprint_errors": fingerprint_errors}


def build_manifest(files, cap, previous_records, execution=DEFAULT_EXECUTION):
    if execution.io_workers == 1 or len(files) <= execution.io_batch_files:
        return _manifest_batch(files, cap, previous_records)
    read_batch = partial(_manifest_batch, cap=cap, previous_records=previous_records)
    batches = ordered_batches(read_batch, files, execution)
    built = next(batches)
    for batch in batches:
        for key, value in batch.items():
            if key == "unchanged":
                built[key].update(value)
            else:
                built[key].extend(value)
    return built


@dataclass(frozen=True)
class BuildResult:
    meta: dict
    records: tuple


@dataclass(frozen=True, kw_only=True)
class BuildInputs:
    built: dict
    name_map: dict
    k_map: dict
    previous_relations: tuple | None
    previous_meta: dict
    reason: str | None


def _regular_inputs(root, files, cap, profile, panel_anchors, incremental, python_analyzer, execution):
    previous = load_prev_generation(root) if incremental else None
    previous_path, previous_meta = previous or (None, {})
    previous_manifest = previous_records = None
    unavailable = "没有上一代索引（manifest/edges 缺失）⇒ 走全量"
    inc_reason = None
    if incremental and previous is None:
        inc_reason = unavailable
    elif previous is not None:
        previous_profile = previous_meta.get("analysis_profile")
        if previous_profile != profile:
            old_panel_anchors = (isinstance(previous_profile, dict)
                                 and previous_profile.get("panel_anchor_revision"))
            inc_reason = ("分析模块、内容上限或面板配置与上次不同，需要重新读取工作区"
                          if panel_anchors or old_panel_anchors else
                          "分析模块或内容上限与上次不同，需要重新读取工作区")
        else:
            try:
                records = read_manifest(previous_path)
                previous_records = {row["path"]: row for row in records}
                previous_manifest = records
            except (OSError, ValueError, TypeError, KeyError, RecursionError):
                inc_reason = unavailable

    built = build_manifest(files, cap, previous_records, execution)
    name_map, k_map = name_maps_of(built["manifest"])

    # Only load the old relation files if both the namespaces and package
    # initializers still allow reusing their resolved paths.
    previous_relations = None
    if previous_manifest is not None:
        p_nm, p_km = name_maps_of(previous_manifest)
        if p_nm == name_map and p_km == k_map:
            changed_initializer = python_analyzer is not None and any(
                posixpath.basename(row["path"]) == "__init__.py" and row["path"] not in built["unchanged"]
                for row in built["manifest"]
            )
            if changed_initializer:
                inc_reason = "Python 包初始化文件有变化，需要重新解析引用"
            else:
                previous_relations = load_prev_relations(previous_path)
                if previous_relations is None:
                    inc_reason = unavailable
                    built = build_manifest(files, cap, None, execution)
                    name_map, k_map = name_maps_of(built["manifest"])
        else:
            dn = len(set(p_nm) ^ set(name_map))
            dk = len(set(p_km) ^ set(k_map))
            diff_same_name = sum(1 for k in set(p_nm) & set(name_map) if p_nm[k] != name_map[k])
            inc_reason = ("名字表变了（仅名字差异 %d 个 / K 编号差异 %d 个 / "
                          "**同名候选名单变化 %d 个**）⇒ 任意文件都可能受影响 ⇒ 走全量"
                          % (dn, dk, diff_same_name))
    if inc_reason is not None:
        note("★ --incremental：" + inc_reason)
    return BuildInputs(built=built, name_map=name_map, k_map=k_map, previous_relations=previous_relations,
                       previous_meta=previous_meta, reason=inc_reason)


def build_index(root, *, content_cap_mb, modules, boundaries=(), incremental=False,
                workspace_scan=None, panel_anchors=False, execution=DEFAULT_EXECUTION, tracking=None,
                storage=None, recover_storage=False):
    """Build and publish an index, returning the metadata and CLI records."""
    snapshot = tracking.snapshot if tracking is not None else None
    if snapshot is None:
        close_index_reads()
    root = workspace_path(root)
    os.makedirs(os.path.join(root, INDEX_DIRNAME), exist_ok=True)
    patterns = load_ignore(root) if workspace_scan is None else workspace_scan["ignore_patterns"]
    cap = int(content_cap_mb * 1024 * 1024)
    python_analyzer = modules.enabled.get("python-imports")
    panel_anchors = bool(boundaries or panel_anchors)
    plain_references = partial(references_at, panel_anchors=True) if panel_anchors else references_at
    markdown_references = partial(references_at, panel_anchors=panel_anchors, markdown=True)
    profile = analysis_profile(content_cap_mb, modules, boundaries, panel_anchors, root=root)

    t0 = time.time()
    scan = workspace_scan if workspace_scan is not None else scan_workspace(root, patterns, boundaries)
    files = scan["files"]
    skipped = scan["skipped"]
    skipped_files = scan["skipped_files"]
    skipped_capped = scan["skipped_capped"]
    tool_artifact_files = scan["tool_artifact_files"]
    scan_diagnostics = scan["diagnostics"]
    prepared = tracking.prepared if tracking is not None else None
    with index_read_scope():
        inputs = prepared if prepared is not None else _regular_inputs(
            root, files, cap, profile, panel_anchors, incremental, python_analyzer, execution)
    built = inputs.built
    name_map, k_map = inputs.name_map, inputs.k_map
    inc_edges_ok = inputs.previous_relations is not None
    previous_edges, previous_anchors = inputs.previous_relations or ({}, {})
    manifest = built["manifest"]
    content_cap_hit = built["content_cap_hit"]
    unchanged = built["unchanged"]
    file_stat_errors = built["file_stat_errors"]
    fingerprint_errors = built["fingerprint_errors"]
    by_path = {row["path"]: row for row in manifest}

    # ── L2 引用图层：逐行保留原文证据，补充语法分析器给出的路径
    edges = {}
    # ★ 2026-09-27 加（P3）：**外部锚点** —— 在本工作区内解析不到的 token 不再丢弃，
    #   而是记进 external.jsonl，供父级 `wsidx index build` 用兄弟空间的名字表去解析。
    #   ★ 这是为了解决 GPT 提案的最大漏洞：**分层后跨空间边会丢**（提案 §5 自己也要求不能丢）✗✓
    #   键 = (from, form, token) ⇒ 同一文件重复提及同一 token 只记一条，体积可控 ✓
    externals = {}
    ext_capped = bool(panel_anchors and inc_edges_ok and inputs.previous_meta.get("external_anchors_capped"))
    EXTERNAL_CAP = 200000          # 依据：与 walk 的 CAP 同源（实测最大工作区 16.5 万文件），留 ~1.2 倍余量
    scanned = 0

    @cache
    def initializer_bindings(rel):
        size = by_path[rel]["size"]
        if size > cap:
            return False
        if tracking is not None:
            return tracking.initializer(rel, python_analyzer, by_path[rel])
        text = read_text(long_path(os.path.join(root, rel)), cap, size=size)
        return python_analyzer.initializer_bindings(text)

    for rel, ap in files:
        r = by_path.get(rel)
        if not r or r["kind"] == "binary":
            continue
        reader = CONTENT_MODULES.get(r["ext"])
        if r["size"] > cap:
            if reader:
                r["content_state"] = "over-limit"
            continue
        # ★★ 遗留②：内容未变 **且** 名字表未变 ⇒ 该文件的边与外部锚点**原样复用** ✓
        if inc_edges_ok and rel in unchanged:
            for e in previous_edges.get(rel, ()):
                if prepared is not None:
                    e = e.copy()
                edges[(e["from"], e["to"], e["form"])] = e
            for x in previous_anchors.get(rel, ()):
                if panel_anchors and len(externals) >= EXTERNAL_CAP:
                    ext_capped = True
                    break
                externals[(x["from"], x["form"], x["token"])] = x
            continue
        txt, state = (modules.read(ap, cap, size=r["size"]) if tracking is None
                      else tracking.read(rel, ap, r, modules))
        error = None
        if reader:
            r["content_state"] = state
            if state == "unreadable":
                error = "document extraction failed"
        elif txt is None:
            error = "read_text returned no text"
        errors = r.get("content_errors", {})
        if error:
            r["content_errors"] = {**errors, "references": error}
        elif "references" in errors:
            remaining = {phase: message for phase, message in errors.items() if phase != "references"}
            if remaining:
                r["content_errors"] = remaining
            else:
                del r["content_errors"]
        if reader:
            if not txt:
                continue
            if r["size"] <= HEAD_CAP_MB * 1024 * 1024:
                r["head"] = summarize(txt, r["ext"])
                r["lines"] = len(txt.splitlines())
        if txt is None:
            continue
        scanned += 1
        source = {"source_reader": reader} if reader else {}
        imports = {}
        names, numbers, paths, initializer = (
            (name_map, k_map, by_path, initializer_bindings) if tracking is None
            else tracking.lookups(rel, name_map, k_map, by_path, initializer_bindings))
        if python_analyzer and r["ext"] == ".py":
            txt = txt.replace("\r\n", "\n").replace("\r", "\n")
            parsed = python_analyzer.parse_source(txt, rel) if tracking is not None else None
            imports, error = python_analyzer.read_imports(
                txt, rel, paths, initializer, panel_anchors=panel_anchors,
                root_package=profile.get("python_root_package", ""),
                namespace_package=profile.get("python_namespace_package", ""), parsed=parsed)
            r.pop("python_import_error", None)
            if error:
                r["python_import_error"] = error
            if tracking is not None:
                tracking.observe_python(rel, txt, imports, parsed=parsed)
                del parsed  # Release the current tree before reading the next source.
            lines = txt.split("\n")
        else:
            lines = txt.splitlines()
        source_dir = posixpath.dirname(rel)
        extract_references = markdown_references if r["ext"] in MARKDOWN_EXTENSIONS else plain_references
        definitions = document_context(txt, lines) if extract_references is markdown_references else None
        for lineno, line in enumerate(lines, 1):
            text_refs = (extract_references(line, names, numbers, source_dir, paths,
                                            definitions=definitions, number=lineno)
                         if definitions else extract_references(line, names, numbers, source_dir, paths))
            tokens = chain(text_refs, imports.get(lineno, ()))
            # ★ 预先算好「去掉首尾空白后的行」以及 token 位置的换算量
            stripped = line.strip()
            lead = len(line) - len(line.lstrip())
            for token in tokens:
                form, tok, raw_pos, literal, cands = token[:5]
                provenance = {"definition": token[5]} if len(token) == 6 else source
                if not cands:
                    # ★ 本地解析不到 ⇒ 记为外部锚点（供跨空间解析），**不丢弃** ✓
                    ek = (rel, form, tok)
                    if ek not in externals:
                        if len(externals) >= EXTERNAL_CAP:
                            ext_capped = True
                        else:
                            pos = max(0, raw_pos - lead)
                            lo = max(0, pos - SNIPPET_PAD)
                            externals[ek] = {
                                "from": rel, "form": form, "token": tok,
                                "token_literal": literal, "line": lineno,
                                "token_offset": pos - lo,
                                "snippet": stripped[lo: pos + len(literal) + SNIPPET_PAD],
                                **provenance}
                    continue
                # ★ 以 token **原文**为中心截取 ⇒ 原文必定在 snippet 内（判据 §1 ①-b 要求 100%）
                pos = max(0, raw_pos - lead)
                lo = max(0, pos - SNIPPET_PAD)
                snip = stripped[lo: pos + len(literal) + SNIPPET_PAD]
                for to in cands:
                    if to == rel:
                        continue
                    key = (rel, to, form)
                    if key in edges:
                        edge = edges[key]
                        edge["count"] += 1
                        occurrence = {
                            "line": lineno, "snippet": snip, "token_literal": literal,
                            "token_offset": pos - lo, "column": raw_pos + 1,
                        }
                        if "definition" in provenance:
                            occurrence["definition"] = provenance["definition"]
                        edge.setdefault("additional_occurrences", []).append(occurrence)
                        continue
                    # ★ 判据 §1 ①-2：证据形态只算**一次**，`edge_type` **只从它派生** ——
                    #   绝不给 `edge_type_of` 喂别的信息（那会让它从"确定性派生"退化成"语义猜测"）✗✓
                    _ec = RESOLVED_PATH_EVIDENCE.get(form)
                    if _ec is None:
                        _ec = evidence_class_of(snip[:pos - lo], snip[pos - lo + len(literal):])
                    edges[key] = {"from": rel, "to": to, "form": form,
                                  "token": tok, "line": lineno,
                                  # ★ token = 归一化键（供查找/去重）；token_literal = 原文（供定位）
                                  "token_literal": literal,
                                  "token_offset": pos - lo,
                                  "snippet": snip,
                                  # ★ 证据形态（纯确定性；判据 ④）· 关系类型（判据 §1，纯函数）
                                  "evidence_class": _ec,
                                  "edge_type": edge_type_of(_ec),
                                  "count": 1, "ambiguous": len(cands) > 1,
                                  # ★ 2026-09-27 加：候选数。只有 true/false 太粗 ——
                                  #   实测 `AGENTS.md` 这一个 token 就命中 18 个同名文件，
                                  #   2 个候选与 18 个候选的「可信度」完全不是一回事 ✗✓
                                  "candidates": len(cands),
                                  # ★ 2026-09-27 加：目录树距离（0=同目录）。见 scope_distance() 的注释
                                  "scope_distance": scope_distance(rel, to),
                                  **provenance}

    if snapshot is not None:
        patch = tracking.plan_sqlite_relations(list(edges.values()), list(externals.values()), by_path, unchanged)
        elist, xlist = patch.edges, patch.anchors
        totals = patch.counts
        ext_capped |= totals["external_anchors"] > EXTERNAL_CAP
    else:
        indegree = Counter(edge["to"] for edge in edges.values())
        score_relations(edges.values(), {row["path"]: row.get("fingerprint") for row in manifest}, indegree.__getitem__)
        elist = sorted(edges.values(), key=lambda edge: (edge["to"], edge["from"], edge["form"]))
        xlist = sorted(externals.values(), key=lambda row: (row["from"], row["form"], row["token"]))
        totals = {**relation_counts(elist), "edges": len(elist), "external_anchors": len(xlist)}

    inv = {}
    analysis_coverage = {}
    import_errors = []
    summary_errors, reference_errors = [], []
    for r in manifest:
        inv[r["ext"] or "(无扩展名)"] = inv.get(r["ext"] or "(无扩展名)", 0) + 1
        if "content_state" in r:
            record_content_state(analysis_coverage, r, r["content_state"])
        if "python_import_error" in r:
            import_errors.append({"path": r["path"], **r["python_import_error"]})
        for phase, error in r.get("content_errors", {}).items():
            bucket = summary_errors if phase == "summary" else reference_errors
            bucket.append({"path": r["path"], "phase": phase, "error": error})
    content_scan_errors = summary_errors + reference_errors
    if import_errors:
        analysis_coverage["python_import_errors"] = {
            "count": len(import_errors), "samples": import_errors[:20]}

    seen_total = len(manifest) + skipped_files
    coverage_ratio = (len(manifest) / seen_total) if seen_total else 1.0
    exclusion_counts = {}
    for reason in skipped.values():
        exclusion_counts[reason] = exclusion_counts.get(reason, 0) + 1
    skipped_kinds = scan_diagnostics.get("skipped_kinds", {})
    excluded_dir_paths = sorted(p for p, kind in skipped_kinds.items() if kind == "directory")
    excluded_file_paths = sorted(p for p, kind in skipped_kinds.items() if kind == "file")
    enumeration_errors = scan_diagnostics.get("enumeration_errors", [])
    excluded_count_errors = scan_diagnostics.get("excluded_count_errors", [])
    link_exclusions = scan_diagnostics.get("link_exclusions", [])
    scan_complete = not (enumeration_errors or file_stat_errors or content_scan_errors
                         or fingerprint_errors or link_exclusions)
    coverage_ratio_complete = not (enumeration_errors or file_stat_errors or excluded_count_errors
                                   or skipped_capped or link_exclusions)
    inventory_complete = coverage_ratio_complete and not fingerprint_errors

    # ★ 代际（P4 判据 §4 ⑤-a）：每次 build 递增。
    #   用途：让查询能判定「我读到的索引是哪一代」，并配合陈旧探针给 STALE_INDEX ✓
    #   读旧的 meta 时用 utf-8-sig（容忍 BOM，见 read_text 处说明）✓
    generation = next_generation_number(root)

    meta = {
        "schema": SCHEMA,
        # ★ Lattice 第三期 ②-1：产物形状版本
        #   ⇒ 控制面据此判「这份产物配不配得上当前工具」，防止**静默下发形状过期的数据** ✓
        #   （实测动机见 ARTIFACT_VERSION 常量处的注释：有旧索引 100% 缺字段的活样例）
        "artifact_version": ARTIFACT_VERSION,
        "root_hint": display_path(root),
        "generation": generation,
        "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "built_at_epoch": int(time.time()),
        "build_seconds": round(time.time() - t0, 2),
        "files": len(manifest),
        **totals,
        "content_scanned": scanned,
        "analysis_profile": profile,
        # ★ 遗留②：增量诊断（调用方必须能看到"这次到底增量了没有、为什么"）✓
        "incremental": {
            "requested": bool(incremental),
            "applied": bool(inc_edges_ok),
            "unchanged_files": len(unchanged),
            "reason": inputs.reason,
        },
        "external_anchors_capped": ext_capped,
        "edge_type_def": {
            "reference": "提及/引用（B-* / C-bare 全部落这里）",
            "dependency": "导入形式的证据（A-import），包括解析到树内路径的 Python 导入",
            "constraint": "★ 需要语义 ⇒ 工具**永不产出**（枚举保留）",
            "validation": "★ 需要语义 ⇒ 工具**永不产出**（枚举保留）",
            "history": "★ 来自 git cochange，**不进** edges.jsonl",
            "candidate": "★ 来自 candidates.jsonl，**不进** edges.jsonl（物理隔离）",
        },
        "verification_state_def": {
            "verified": "路径唯一且最近，满足该关系的确认条件",
            "candidate": "路径有歧义、普通提及距离过远或包属性与子模块的绑定未确认",
            "unknown": "引用工作区之外的目标（本期无产出）",
            "invalid": "已被证伪（预留，本期不产出）",
        },
        "coverage": {
            "forms": ["filename-token", "K-number-token", "quoted-relative-path", "markdown-inline-link",
                      "markdown-reference-link"]
                     + (["python-import", "python-dynamic-import", SUBMODULE_CANDIDATE] if python_analyzer else []),
            **analysis_coverage,
            **({"panel_boundaries": boundaries} if boundaries else {}),
            # ★ 覆盖率是一等事实（2026-09-27 加，大型工作区实测暴露）
            "covered_files": len(manifest),
            "excluded_files": skipped_files,
            "tool_artifact_files": tool_artifact_files,
            "excluded_files_capped": skipped_capped,
            "seen_files_total": seen_total,
            "coverage_ratio": round(coverage_ratio, 4),
            # The numeric ratio is retained for compatibility; the state says
            # whether its denominator and the indexed content were fully observed.
            "coverage_ratio_state": "exact" if coverage_ratio_complete else "unknown",
            "inventory_complete": inventory_complete,
            "scan_complete": scan_complete,
            "enumeration_errors": {"count": len(enumeration_errors),
                                   "samples": enumeration_errors[:20]},
            "file_stat_errors": {"count": len(file_stat_errors),
                                 "samples": file_stat_errors[:20]},
            "content_scan_errors": {"count": len(content_scan_errors),
                                    "samples": content_scan_errors[:20]},
            "fingerprint_errors": {"count": len(fingerprint_errors),
                                   "samples": fingerprint_errors[:20]},
            "excluded_count_errors": {"count": len(excluded_count_errors),
                                      "samples": excluded_count_errors[:20]},
            "directory_links_not_followed": {"count": len(link_exclusions),
                                             "samples": link_exclusions[:20]},
            "exclusion_counts": dict(sorted(exclusion_counts.items())),
            "excluded_path_counts": {"directories": len(excluded_dir_paths),
                                     "individual_files": len(excluded_file_paths)},
            "exclusion_samples": [{"path": p, "kind": skipped_kinds.get(p), "reason": reason}
                                  for p, reason in sorted(skipped.items())[:20]],
            "content_size_cap_mb": content_cap_mb,
            "head_size_cap_mb": HEAD_CAP_MB,
            "snippet_pad": SNIPPET_PAD,
            "skipped_dirs_builtin": sorted(SKIP_DIRS),
            "ignore_file": IGNORE_FILE if os.path.isfile(os.path.join(root, IGNORE_FILE)) else None,
            "ignore_patterns": patterns,
            "excluded_dirs": len(excluded_dir_paths),
            "excluded_dir_samples": excluded_dir_paths[:20],
            "excluded_file_samples": excluded_file_paths[:20],
            "binary_ext_not_read": sorted(BINARY_EXT),
            "over_cap_not_read": len(content_cap_hit),
            "ext_histogram": dict(sorted(inv.items(), key=lambda kv: -kv[1])[:30]),
        },
        "caveat": (
            "引用证据覆盖文件名、K 编号、引号里的相对路径，以及当前分析模块能定位的 Python 导入。"
            "结果受文件范围、可读格式和大小上限约束。文档引用的行号来自提取后的文本。"
        ),
    }
    database = sqlite_database_at(root)
    use_sqlite = storage == "sqlite" or (storage is None and database is not None)
    if use_sqlite:
        if recover_storage and database is not None:
            try:
                with index_read_scope():
                    current_index_dir(root)
            except ValueError:
                database = None
        if database is None and (not inventory_complete or ext_capped):
            raise ValueError("项目文件清单或锚点覆盖不完整，SQLite 存储切换已取消")
        sidecar = tracking.complete(root, scan, by_path, elist, xlist, meta, canonical=True) if tracking else None
        if snapshot is not None:
            close_index_reads()
        database, revision, changes = publish_sqlite_generation(
            root, database, by_path, elist, xlist, meta, facts=sidecar[1] if sidecar else None,
            delta=tracking.sqlite_delta() if tracking else None,
            maintenance=tracking.maintenance if tracking else None)
        if tracking is not None:
            tracking.published_sqlite(database, revision, changes)
        mirror_errors = []
    elif tracking is None:
        published_dir, mirror_errors = publish_build_generation(root, manifest, elist, xlist, meta)
    else:
        sidecar = tracking.complete(root, scan, by_path, elist, xlist, meta)
        published_dir, mirror_errors = publish_build_generation(root, manifest, elist, xlist, meta, sidecar=sidecar)
        tracking.published(published_dir, mirror_errors)
    records = (
        {"rec": "meta", "cmd": "build", "coverage": meta["coverage"], "analysis_profile": profile,
         "caveat": meta["caveat"]},
        {"rec": "row", "artifact": "manifest.jsonl", "lines": len(manifest)},
        {"rec": "row", "artifact": "edges.jsonl", "lines": meta["edges"]},
        {"rec": "row", "artifact": "external.jsonl", "lines": meta["external_anchors"], "capped": ext_capped,
         "means": "本地解析不到的 token（外部锚点）⇒ 供 `wsidx index build` 做跨空间解析"},
        {"rec": "row", "artifact": "meta.json", "build_seconds": meta["build_seconds"],
         "content_scanned": scanned, "ambiguous_edges": meta["ambiguous_edges"]},
    )
    if use_sqlite:
        records[0].update(storage="sqlite", generation_id=revision)
        for record, table in zip(records[1:], ("files", "edges", "anchors", "state")):
            record.update(artifact=database.name, table=table)
    note("★ 建索引完成：%d 文件 / %d 条引用边 / 扫正文 %d 个 / 耗时 %.2fs"
         % (len(manifest), meta["edges"], scanned, meta["build_seconds"]))
    note("★ 被排除路径 %d 个（口径已写入 %s，禁止用 0 命中推「不存在」）"
         % (len(skipped), database.name if use_sqlite else "meta.json"))
    if inventory_complete and not scan_complete:
        note("★ 文件清单已核验，部分正文未能读取；详见 meta.coverage.content_scan_errors")
    elif not inventory_complete:
        note("★ 本次扫描不完整：枚举/读取/指纹诊断见 meta.coverage；结果不能当成完整工作区视图")
    if mirror_errors:
        note("★ 活跃代际已完整发布到 %s；旧路径兼容副本未全部更新：%s"
             % (os.path.relpath(published_dir, root), mirror_errors))
    return BuildResult(meta, records)


def cmd_build(args):
    from wsidx_core.panels import panel_boundaries, panel_lock

    root = os.path.abspath(args.root)
    os.makedirs(root, exist_ok=True)
    with panel_lock(root):
        result = build_index(
            root, content_cap_mb=args.content_cap_mb,
            modules=AnalysisModules(getattr(args, "disable_module", ())),
            boundaries=panel_boundaries(root),
            incremental=getattr(args, "incremental", False),
            execution=execution_for(args, "build"),
            recover_storage=getattr(args, "force", False),
        )
    for record in result.records:
        emit(record)
    return 0
