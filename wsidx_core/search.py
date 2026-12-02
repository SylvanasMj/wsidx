"""Lexical search helpers: normalization, term splitting, field matching."""

import difflib
import os
import re
import unicodedata

from wsidx_core.file_fingerprint import DEFAULT_CONTENT_CAP_MB
from wsidx_core.content_readers import CONTENT_MODULES, record_content_state


def search_norm(value):
    """Normalize search text without assigning any semantic meaning."""
    value = unicodedata.normalize("NFKC", str(value or ""))
    value = value.replace("\\", "/")
    return " ".join(value.casefold().split())


def search_terms(query):
    """Split a small human query into deterministic lexical terms."""
    raw = re.findall(r"[^\s,，、;；]+", str(query or ""))
    return [(x, search_norm(x)) for x in raw if search_norm(x)]


def _search_field_values(record, fields, root, modules, diag):
    values = {
        "path": record.get("path") or "",
        "basename": os.path.basename(record.get("path") or ""),
        "head": record.get("head") or "",
    }
    if "content" in fields:
        path = os.path.join(root, record["path"])
        cap = int(DEFAULT_CONTENT_CAP_MB * 1024 * 1024)
        text, state = modules.read(path, cap, size=record.get("size"))
        record_content_state(diag, record, state)
        if text is not None:
            diag["content_scanned"] += 1
            try:
                size = os.path.getsize(path)
                diag["content_bytes_read"] += min(size, cap)
                if size > cap and record.get("ext") not in CONTENT_MODULES:
                    diag["content_prefix_only"] = diag.get("content_prefix_only", 0) + 1
            except OSError:
                pass
        else:
            unavailable = diag.setdefault("content_unavailable", {})
            unavailable[state] = unavailable.get(state, 0) + 1
        values["content"] = text or ""
    return {k: v for k, v in values.items() if k in fields}


def first_literal_line(text, literal):
    """Report a physical line only for an exact spelling in the same decoded source."""
    offset = text.find(literal)
    if offset >= 0:
        return 1 + text.count("\n", 0, offset) + text.count("\r", 0, offset) - text.count("\r\n", 0, offset)


def _search_match(term, values, allow_fuzzy=True):
    """Return the strongest lexical match for one term, or None.

    The returned tier is a ranking signal only.  Search rows remain candidates
    and never become graph edges or verified facts.
    """
    best = None
    for field, value in values.items():
        if not value:
            continue
        base = os.path.basename(value)
        stem = os.path.splitext(base)[0]
        options = ((field, value, False), (field, base, False), (field, stem, True))
        for f, candidate, extensionless in options:
            if not candidate:
                continue
            raw_candidate = str(candidate).casefold()
            if raw_candidate == term:
                hit = (1 if extensionless else 0, 0.98 if extensionless else 1.0,
                       f, "normalized" if extensionless else "exact")
            elif search_norm(candidate) == term:
                hit = (1, 0.98, f, "normalized")
            elif term in search_norm(candidate):
                hit = (2, 0.82, f, "substring")
            else:
                hit = None
            if hit and (best is None or hit[0] < best[0] or
                        (hit[0] == best[0] and hit[1] > best[1])):
                best = hit
    if best is not None or not allow_fuzzy or len(term) < 3:
        return best
    # Fuzzy is deliberately basename/stem-only and length-gated to avoid
    # turning short Chinese terms into a broad noisy scan.
    for field, value in values.items():
        if field not in ("path", "basename", "head"):
            continue
        tokens = re.findall(r"[A-Za-z0-9_\u4e00-\u9fff]+", value)
        for token in tokens:
            token_norm = search_norm(token)
            ratio = difflib.SequenceMatcher(None, term, token_norm).ratio()
            fuzzy_score = 0.45 + ratio * 0.45
            if ratio >= 0.72 and (best is None or
                                  (best[0] == 3 and fuzzy_score > best[1])):
                best = (3, fuzzy_score, field, "fuzzy")
    return best
