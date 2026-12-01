"""Workspace traversal and exclusion rules for WSIDX."""

import fnmatch
import os
import stat

from wsidx_core.contracts import IGNORE_FILE, INDEX_DIRNAME, TUNE_SCRATCH_PREFIX
from wsidx_core.filesystem_paths import long_path
from wsidx_core.text_reader import read_text


# ── 默认不遍历的目录（★ 通用项：VCS / 缓存 / 依赖，不含任何项目专属名字 ✓）
SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__",
    ".venv", "venv", ".idea", ".mypy_cache", ".pytest_cache",
    INDEX_DIRNAME, ".trash", "$RECYCLE.BIN",
}


def load_ignore(root):
    """读工作区根的 .wsidxignore（★ 项目专属规则放工作区，不放本工具 ✓ —— Policy §5）"""
    pats = []
    p = os.path.join(long_path(root), IGNORE_FILE)
    if os.path.isfile(p):
        for ln in (read_text(p) or "").splitlines():
            s = ln.strip()
            if s and not s.startswith("#"):
                pats.append(s)
    return pats


def ignored(rel, patterns):
    for pat in patterns:
        if fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(os.path.basename(rel), pat):
            return pat
        # 目录形式：`_历史归档_*` 也应命中 `_历史归档_x/a.md`
        if pat.endswith("/"):
            if rel.startswith(pat) or ("/" + pat) in ("/" + rel):
                return pat
        if fnmatch.fnmatch(rel, pat.rstrip("/") + "/*"):
            return pat
    return None


def is_directory_link(path):
    """Detect directory symlinks and Windows junctions without following them."""
    isjunction = getattr(os.path, "isjunction", None)
    if os.name != "nt" or isjunction is not None:
        return os.path.islink(path) or bool(isjunction and isjunction(path))
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return (stat.S_ISLNK(info.st_mode)
            or info.st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT)


def walk(root, patterns, diagnostics=None, panel_boundaries=(), *, start=None):
    """产出 (rel, abspath)。rel 一律用 `/` 分隔（★ 跨平台 + agent 友好 ✓）

    ★ 2026-09-27 修（大型工作区实测暴露的真缺陷）：
      原版只记 `skipped[rel] = 原因` ⇒ 口径里只有 **299 个目录**，
      但那 299 个目录里装着 **158,407 个文件**（全盘 165,719，索引只收 7,312 ⇒ **覆盖率 4.4%**）✗✓
      实测后果：`find README.md` 报 **9 份**，而磁盘上其实有 **3,227 份** —— 
      ★ 一个只看结果的 agent 会自信地说"有 9 份" ✗✓
      ⇒ 修法：**把被排除目录里的文件数也数出来**，让覆盖率成为一等事实 ✓
      ⇒ 与「0 命中 ≠ 不存在」同族：★ **低覆盖 ≠ 全知，且必须显式说** ✓
    """
    out = []
    skipped = {}
    skipped_kinds = {}
    skipped_files = 0
    tool_artifact_files = 0
    capped = False
    enumeration_errors = []
    excluded_count_errors = []
    link_exclusions = []

    def _walk_error(target, phase):
        def record(exc):
            target.append({"path": getattr(exc, "filename", None),
                           "errno": getattr(exc, "errno", None),
                           "error": str(exc), "phase": phase})
        return record
    # ★ 300000 的依据（2026-09-27 补，原为无依据魔数）：
    #   实测某大型工作区全盘 165,201 个文件（含 node_modules）
    #   ⇒ 取 30 万 ≈ **1.8 倍余量**：既能让绝大多数工作区数准，
    #     又能在遇到病态目录时提前止损（计数本身要走一遍被排除目录，是额外 IO）✓
    CAP = 300000                      # 被排除目录的计数上限，防止极端目录把建索引拖死
    root = long_path(root)
    boundaries = {os.path.normcase(path) for path in panel_boundaries}
    for dirpath, dirnames, filenames in os.walk(
            root if start is None else long_path(start), onerror=_walk_error(enumeration_errors, "workspace")):
        rel_dir = os.path.relpath(dirpath, root).replace("\\", "/")
        if rel_dir == ".":
            rel_dir = ""
        keep = []
        for d in sorted(dirnames):
            rel = (rel_dir + "/" + d) if rel_dir else d
            if boundaries and os.path.normcase(rel) in boundaries:
                continue
            reason = None
            if is_directory_link(os.path.join(dirpath, d)):
                reason = "directory-link-not-followed"
                link_exclusions.append({"path": rel, "kind": "directory-link",
                                        "reason": reason})
            elif d in SKIP_DIRS:
                reason = "builtin:vcs-or-cache"
            else:
                hit = ignored(rel + "/", patterns)
                if hit:
                    reason = "ignore:" + hit
            if reason:
                skipped[rel] = reason
                skipped_kinds[rel] = ("directory-link" if reason == "directory-link-not-followed"
                                      else "directory")
                # ★ 数一数这个被排除的目录里到底有多少文件（带上限 ✓）
                count_tool_artifacts = (d == INDEX_DIRNAME)
                if reason == "directory-link-not-followed":
                    # Do not even enumerate the target for an explicit link exclusion.
                    pass
                elif count_tool_artifacts:
                    artifact_dir = os.path.join(dirpath, d)
                    for _dp, _dn, _fn in os.walk(
                            artifact_dir,
                            onerror=_walk_error(excluded_count_errors, "tool-artifact-count")):
                        if _dp == artifact_dir:
                            _dn[:] = [name for name in _dn if not name.startswith(TUNE_SCRATCH_PREFIX)]
                        tool_artifact_files += len(_fn)
                elif not capped:
                    for _dp, _dn, _fn in os.walk(
                            os.path.join(dirpath, d),
                            onerror=_walk_error(excluded_count_errors, "excluded-file-count")):
                        for _child in list(_dn):
                            _child_path = os.path.join(_dp, _child)
                            if boundaries and os.path.normcase(os.path.relpath(_child_path, root)) in boundaries:
                                _dn.remove(_child)
                                continue
                            if is_directory_link(_child_path):
                                _child_rel = os.path.relpath(_child_path, root).replace("\\", "/")
                                _link = {"path": _child_rel, "kind": "directory-link",
                                         "reason": "directory-link-not-followed"}
                                if _link not in link_exclusions:
                                    link_exclusions.append(_link)
                                _dn.remove(_child)
                        skipped_files += len(_fn)
                        if skipped_files > CAP:
                            capped = True
                            break
                continue
            keep.append(d)
        dirnames[:] = keep
        for f in filenames:
            rel = (rel_dir + "/" + f) if rel_dir else f
            if boundaries and os.path.normcase(rel) in boundaries:
                continue
            hit = ignored(rel, patterns)
            if hit:
                skipped[rel] = "ignore:" + hit
                skipped_kinds[rel] = "file"
                skipped_files += 1
                continue
            out.append((rel, os.path.join(dirpath, f)))
    if diagnostics is not None:
        diagnostics["enumeration_errors"] = enumeration_errors
        diagnostics["excluded_count_errors"] = excluded_count_errors
        diagnostics["skipped_kinds"] = skipped_kinds
        diagnostics["link_exclusions"] = sorted(link_exclusions, key=lambda r: r["path"])
    return out, skipped, skipped_files, capped, tool_artifact_files


__all__ = ("SKIP_DIRS", "load_ignore", "ignored", "is_directory_link", "walk")
