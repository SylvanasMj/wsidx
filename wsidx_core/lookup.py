"""Resolve indexed paths without losing literal filenames or picking an arbitrary match."""


def has_current_prefix(path):
    return path.startswith(("./", ".\\"))


def norm(path):
    path = path.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path


def resolve_candidates(manifest, query, *, exact_path=False):
    """Prefer the literal relative path, then a case-folded path, then a component suffix."""
    exact_path = exact_path or has_current_prefix(query)
    query = norm(query)
    folded = query.casefold()
    suffix = "/" + folded
    exact = []
    tails = []
    for record in manifest:
        path = record["path"]
        if path == query:
            return {"path": path, "ambiguous": False, "candidates": [path]}
        key = path.casefold()
        if key == folded:
            exact.append(path)
        elif not exact_path and key.endswith(suffix):
            tails.append(path)
    hits = exact or tails
    return {"path": hits[0] if len(hits) == 1 else None, "ambiguous": len(hits) > 1, "candidates": hits}


def resolve(manifest, query):
    """Return a unique path for callers that only accept one target."""
    return resolve_candidates(manifest, query)["path"]
