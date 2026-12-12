"""Index freshness: bounded staleness probe and baseline integrity summary."""

import os
from functools import partial
from heapq import nlargest

from wsidx_core.contracts import PYTHON_IMPORT_REVISION, REFERENCE_REVISION, STALE_PROBE_N
from wsidx_core.execution import DEFAULT_EXECUTION, ordered_batches
from wsidx_core.generation_store import current_index_dir, has_manifest, is_sqlite_index, read_manifest
from wsidx_core.file_fingerprint import file_record_state
from wsidx_core.filesystem_paths import long_path


def baseline_integrity(meta):
    """Summarize scan baseline completeness independently of the freshness probe."""
    coverage = (meta or {}).get("coverage") or {}
    scan_complete = coverage.get("scan_complete")
    ratio_state = coverage.get("coverage_ratio_state")
    if (scan_complete is False or ratio_state == "unknown"
            or (coverage.get("directory_links_not_followed") or {}).get("count", 0) > 0):
        return "incomplete"
    if scan_complete is True and ratio_state == "exact":
        return "complete"
    return "unknown"


def project_baseline_usable(meta):
    """An observed inventory can be maintained while its content gaps remain reported."""
    if meta.get("external_anchors_capped"):
        return False
    coverage = meta.get("coverage") or {}
    if "inventory_complete" in coverage:
        return coverage["inventory_complete"] is True
    return baseline_integrity(meta) == "complete"


def brief_status(record):
    """Carry the bounds of a sampled query into a small response."""
    result = {}
    if record.get("relation_rules"):
        result["relation_rules"] = record["relation_rules"]
    integrity = record.get("baseline_integrity")
    if integrity and integrity != "complete":
        result["baseline_integrity"] = integrity
    if record.get("artifact_version_ok") is False:
        result["artifact_version_ok"] = False
    ratio = record.get("coverage_ratio")
    if isinstance(ratio, (int, float)) and ratio < 0.95:
        result["coverage_ratio"] = ratio
    probe = record.get("stale_probe") or {}
    if probe:
        result["new_paths"] = "not-checked"
    state = "stale" if record.get("stale") else probe.get("state")
    if probe.get("error"):
        state = "unknown"
    if state and state != "not-detected":
        result["freshness"] = state
    return result


def relation_rule_status(meta):
    profile = meta.get("analysis_profile") or {}
    stored = profile.get("reference_revision")
    if isinstance(stored, int) and stored < REFERENCE_REVISION:
        return {"relation_rules": {"indexed": stored, "current": REFERENCE_REVISION,
                                   "state": "rebuild-for-current-rules"}}
    python = profile.get("modules", {}).get("python-imports", {})
    if python.get("state") == "available" and python.get("revision", 0) < PYTHON_IMPORT_REVISION:
        return {"relation_rules": {"module": "python-imports", "indexed": python.get("revision"),
                                   "current": PYTHON_IMPORT_REVISION, "state": "rebuild-for-current-rules"}}
    return {}


def _change_batch(root, manifest):
    root = long_path(root)
    changes = {key: [] for key in ("changed", "missing", "unknown")}
    for row in manifest:
        relative = row["path"]
        state = file_record_state(os.path.join(root, relative.replace("/", os.sep)), row)
        if state in changes:
            changes[state].append(relative)
    return changes


def workspace_changes(root, manifest, files, execution=DEFAULT_EXECUTION):
    """Compare an enumerated workspace with a previously published manifest."""
    paths = {row["path"] for row in manifest}
    if execution.io_workers == 1 or len(manifest) <= execution.io_batch_files:
        changes = _change_batch(root, manifest)
    else:
        batches = ordered_batches(partial(_change_batch, root), manifest, execution)
        changes = next(batches)
        for batch in batches:
            for key, paths_in_batch in batch.items():
                changes[key].extend(paths_in_batch)
    changes["new"] = [relative for relative, _ in files if relative not in paths]
    return changes


# ── P4：陈旧索引检测（generation + STALE_INDEX）─────────────────────────
# ★ 探针抽样数 50 的依据（2026-09-27 补）：
#   判据 §4 ⑤-d 要求「检测不得让正常查询变慢超过 20 ms」，而**全盘 walk 实测 8.20 s**
#   （165201 文件）⇒ 每次查询全扫不可能 ✗✓
#   50 次 os.stat 在本机约 <1 ms（可用 stale 命令的实测耗时对拍）✓
def staleness_probe(root, meta, man=None, limit=STALE_PROBE_N, index_path=None):
    """按索引记录的 mtime 选出最近的文件，每次重新核对样本的文件状态。

    样本变化提供确定的陈旧证据。未检出变化的结果只覆盖已核对的样本。
    """
    if man is None:
        d = index_path or current_index_dir(root)
        if is_sqlite_index(d) and 0 <= limit <= STALE_PROBE_N:
            man = d.probe_manifest()
        else:
            man = read_manifest(d) if has_manifest(d) else []
    by_mtime = lambda row: row.get("mtime", 0)
    recent = (nlargest(limit, man, key=by_mtime) if limit >= 0
              else sorted(man, key=by_mtime, reverse=True)[:limit])
    checked = changed = missing = unknown = 0
    samples = []
    root = long_path(root)
    for r in recent:
        p = os.path.join(root, r["path"].replace("/", os.sep))
        state = file_record_state(p, r)
        if state != "missing":
            checked += 1
        if state in ("changed", "missing"):
            changed += 1
            if len(samples) < 3:
                samples.append({"path": r["path"],
                                "why": "文件缺失" if state == "missing" else "文件状态或内容指纹不符"})
            if state == "missing":
                missing += 1
        elif state == "unknown":
            unknown += 1
            if len(samples) < 3:
                samples.append({"path": r["path"], "why": "缺少可核验的内容指纹或文件不可读"})
    probe_state = "stale" if changed else ("unknown" if unknown else "not-detected")
    out = {
        "checked": checked,
        "changed": changed,
        "missing": missing,
        "unknown": unknown,
        "stale": changed > 0,
        "state": probe_state,
        "sample_fingerprints_complete": unknown == 0,
        "probe": "重扫清单里 mtime 最大的 %d 个文件" % limit,
        "verdict": (("★ **确定陈旧**：检出 %d 个已变/缺失文件" % changed) if changed else
                    ("★ **状态未知**：抽样中有 %d 个文件缺少可核验指纹" % unknown) if unknown else
                    ("★ 未检出变化（抽样 %d 个）—— 这**不等于**未变 ✗✓" % checked)),
        "samples": samples,
    }
    return out
