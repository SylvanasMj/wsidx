"""Lexical search helpers: normalization, term splitting, field matching."""

import difflib
import io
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
    return [(x, term) for x in raw if (term := search_norm(x))]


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
        return _line_at(text, offset)


def _line_at(text, offset):
    return 1 + text.count("\n", 0, offset) + text.count("\r", 0, offset) - text.count("\r\n", 0, offset)


def search_variants(values):
    """Normalize each field once per file, independent of the number of query terms."""
    for field, value in values.items():
        if not value:
            continue
        yield field, value, search_norm(value), False
        base = os.path.basename(value)
        if base and base != value:
            yield field, base, search_norm(base), False
        stem = os.path.splitext(base)[0]
        if stem and stem != base:
            yield field, stem, search_norm(stem), True


def _search_match(term, values, variants, allow_fuzzy=True):
    """Return the strongest lexical match for one term, or None.

    The returned tier is a ranking signal only.  Search rows remain candidates
    and never become graph edges or verified facts.
    """
    best = None
    for field, candidate, normalized, extensionless in variants:
        if normalized == term:
            if not extensionless and candidate.casefold() == term:
                return 0, 1.0, field, "exact"
            if best is None or best[0] > 1:
                best = (1, 0.98, field, "normalized")
        elif best is None and term in normalized:
            best = (2, 0.82, field, "substring")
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


def match_fields(terms, values, *, literal, fuzzy):
    """Return per-term evidence, distinct non-fuzzy coverage, tier and mean score."""
    if literal:
        query = terms[0][0]
        hits = [{"term": query, "field": "content", "method": "literal"}] if query in values["content"] else []
        return hits, len(hits), 0, 1.0
    variants = tuple(search_variants(values))
    matched, strong = [], set()
    best, score = 3, 0.0
    for original, term in terms:
        hit = _search_match(term, values, variants, allow_fuzzy=fuzzy)
        if hit:
            tier, weight, field, method = hit
            if tier < 3:
                strong.add(term)
            best = min(best, tier)
            score += weight
            matched.append({"term": original, "field": field, "method": method})
    return matched, len(strong), best, score / len(matched) if matched else 0.0


def locate_content(text, query, matched, term_count, frequency):
    """Rank whole phrases, partial phrases, same-line terms, then scattered or missing text."""
    if not text:
        return 3, None
    for hit in matched:
        line = first_literal_line(text, hit["term"])
        if line is not None:
            hit["content_line"] = line
    if term_count < 2:
        return 3, None
    words = {hit["term"] for hit in matched if "content_line" in hit}
    frequency.update(words)
    if len(matched) < term_count or any("content_line" not in hit for hit in matched):
        return 3, None
    if "\n" not in query and "\r" not in query and query in text:
        # "def compute" inside "def compute_tax" remains a hit, but the whole name wins.
        left = r"(?<!\w)" if re.match(r"\w", query[0]) else ""
        right = r"(?!\w)" if re.match(r"\w", query[-1]) else ""
        whole = re.search(left + re.escape(query) + right, text)
        if whole:
            return 0, {"term": query, "line": _line_at(text, whole.start())}
        return 1, {"term": query, "line": first_literal_line(text, query), "partial_word": True}
    # Count only physical line endings, just like first_literal_line.
    words = sorted(words, key=lambda word: (-len(word), word))
    first, *others = words
    for number, source in enumerate(io.StringIO(text, newline=None), 1):
        if first in source and all(word in source for word in others):
            return 2, {"term": first, "same_line": others, "line": number}
    return 3, None


def content_focus(matched, frequency):
    """If terms are scattered, point to one spelling and claim only that spelling."""
    located = [hit for hit in matched if "content_line" in hit]
    if len(located) > 1:
        hit = min(located, key=lambda m: (frequency[m["term"]], -len(m["term"])))
        return {"term": hit["term"], "line": hit["content_line"]}
