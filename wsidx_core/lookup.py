"""Path/query lookup helpers: normalization, unique resolution, ambiguity reporting."""

import os


def norm(p):
    return p.replace("\\", "/").lstrip("./")


def resolve(man, query):
    """把用户给的路径解析成清单里的 path（支持：全路径 / 后缀 / basename）"""
    q = norm(query).lower()
    byp = {r["path"].lower(): r["path"] for r in man}
    if q in byp:
        return byp[q]
    hits = [r["path"] for r in man if norm(r["path"]).lower().endswith("/" + q) or norm(r["path"]).lower() == q]
    if len(hits) == 1:
        return hits[0]
    base = [r["path"] for r in man if os.path.basename(r["path"]).lower() == q]
    if len(base) == 1:
        return base[0]
    return (hits or base or [None])[0]


def resolve_candidates(man, query):
    """Resolve a query to a unique path, or report ambiguity instead of guessing.

    Returns {"path": str|None, "ambiguous": bool, "candidates": [str]}.
    The first candidate is never silently returned when more than one matches.
    """
    q = norm(query).lower()
    byp = {r["path"].lower(): r["path"] for r in man}
    if q in byp:
        return {"path": byp[q], "ambiguous": False, "candidates": [byp[q]]}
    hits = [r["path"] for r in man
            if norm(r["path"]).lower().endswith("/" + q) or norm(r["path"]).lower() == q]
    if len(hits) == 1:
        return {"path": hits[0], "ambiguous": False, "candidates": hits}
    base = [r["path"] for r in man if os.path.basename(r["path"]).lower() == q]
    cands = []
    for item in hits + base:
        if item not in cands:
            cands.append(item)
    if len(cands) == 1:
        return {"path": cands[0], "ambiguous": False, "candidates": cands}
    if len(cands) > 1:
        return {"path": None, "ambiguous": True, "candidates": cands}
    return {"path": None, "ambiguous": False, "candidates": []}
