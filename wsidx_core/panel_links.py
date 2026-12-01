"""Match published cross-panel anchors to specific file targets."""

import os
import posixpath
import re

from wsidx_core.generation_store import scan_anchors


JS_MODULE_SUFFIXES = {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"}
JS_IMPORT_PREFIX = re.compile(r"""(?:\b(?:from|import)\s*|\b(?:import|require)\s*\(\s*)["'`]$""")
PYTHON_IMPORT_FORMS = ("external-python-import", "external-python-dynamic-import")


def target_keys(owner_path, path, ancestor_path=None, package_profile=None):
    """Yield keys for an explicit target. Ancestor lookups use qualified evidence."""
    physical = posixpath.normpath(posixpath.join(owner_path, path))
    if ancestor_path is None:
        yield "filename", posixpath.basename(path).lower()
    yield "relative-path", os.path.normcase(physical)

    stem, suffix = posixpath.splitext(physical)
    if suffix.lower() in JS_MODULE_SUFFIXES:
        yield "extensionless-import", os.path.normcase(stem)
        if os.path.normcase(posixpath.basename(stem)) == os.path.normcase("index"):
            yield "extensionless-import", os.path.normcase(posixpath.dirname(stem))

    if suffix != ".py":
        return
    profile = package_profile or {}
    relative = path if ancestor_path is None else posixpath.relpath(physical, ancestor_path)
    candidates = {physical, physical.removeprefix("src/")}
    if ancestor_path is not None or not profile.get("python_root_package"):
        candidates.update((relative, relative.removeprefix("src/")))
    for field in ("python_root_package", "python_namespace_package"):
        if prefix := profile.get(field):
            candidates.add(posixpath.join(prefix.replace(".", "/"), path))
    for candidate in sorted(candidates):
        module = (candidate[:-len("/__init__.py")] if candidate.endswith("/__init__.py")
                  else candidate[:-len(".py")])
        parts = module.split("/")
        if all(part.isidentifier() for part in parts):
            for form in PYTHON_IMPORT_FORMS:
                yield form, ".".join(parts)


def _anchor_keys(anchor, source_path, match_extensionless):
    form, token = anchor["form"], anchor["token"]
    if form != "relative-path":
        yield form, token
        return

    physical = os.path.normcase(posixpath.normpath(posixpath.join(source_path, token)))
    yield form, physical
    if (not match_extensionless or posixpath.splitext(token)[1]
            or posixpath.splitext(anchor["from"])[1].lower() not in JS_MODULE_SUFFIXES):
        return
    snippet, offset = anchor.get("snippet"), anchor.get("token_offset")
    if (isinstance(snippet, str) and isinstance(offset, int) and 0 < offset <= len(snippet)
            and not snippet.lstrip().startswith(("//", "/*", "*"))
            and JS_IMPORT_PREFIX.search(snippet[:offset])):
        yield "extensionless-import", physical


def anchor_candidates(index, source_path, targets, limit):
    """Keep all matching interpretations as candidates, including ambiguous suffixes."""
    rows = []
    match_extensionless = any(form == "extensionless-import" for form, _ in targets)
    for anchor in scan_anchors(index, required=True):
        for key in _anchor_keys(anchor, source_path, match_extensionless):
            for panel_id, path in targets.get(key, ()):
                if len(rows) >= limit:
                    return rows, True
                rows.append({**anchor, "verification_state": "candidate", "match": key[0],
                             "target_panel": panel_id, "target_path": path})
    return rows, False
