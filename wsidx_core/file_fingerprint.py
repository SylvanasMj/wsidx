"""Raw file fingerprints and manifest-record state checks."""

import hashlib
import io
import os


# ★ 内容读取上限：超过就不读正文（只进清单）。防止 19.8GB 工作区把建索引拖死。
DEFAULT_CONTENT_CAP_MB = 4.0
_HASH_BLOCK = 1024 * 1024


def raw_fingerprint(path, cap_bytes=None, *, size_hint=None):
    """Hash the file to EOF, with a one-byte over-limit check when capped."""
    try:
        if size_hint is None:
            size_hint = os.stat(path).st_size
        if cap_bytes is not None and size_hint > cap_bytes:
            return None
        digest = hashlib.sha1()
        remaining = int(cap_bytes) if cap_bytes is not None else None
        size = min(size_hint + 1, _HASH_BLOCK)
        with io.open(path, "rb") as stream:
            while (block := stream.read(size)):
                if remaining is not None:
                    remaining -= len(block)
                    if remaining < 0:
                        return None
                digest.update(block)
                # Follow a short read with a cheap EOF check. Growing files still use large blocks.
                size = 1 if len(block) < size else _HASH_BLOCK
                if remaining is not None:
                    size = min(size, remaining + 1)
        return digest.hexdigest()[:16]
    except OSError:
        return None


def file_matches_record(path, rec, verify_fingerprint=True):
    """Check a current file against manifest state without trusting coarse mtime."""
    try:
        st = os.stat(path)
    except OSError:
        return False
    if st.st_size != rec.get("size", -1):
        return False
    # New manifests use nanosecond precision.  Missing mtime_ns means an old
    # artifact; do not claim it is unchanged during an incremental build.
    if rec.get("mtime_ns") != getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)):
        return False
    expected = rec.get("fingerprint")
    if verify_fingerprint and expected:
        return raw_fingerprint(path, size_hint=st.st_size) == expected
    if (verify_fingerprint and not expected
            and st.st_size <= DEFAULT_CONTENT_CAP_MB * 1024 * 1024):
        # Old manifests have no byte fingerprint. Reusing one would recreate
        # the historical same-size/same-mtime false negative.
        return False
    return True


def file_record_state(path, rec):
    """Return changed/missing/unchanged/unknown without turning missing evidence into a pass."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unknown"
    if st.st_size != rec.get("size", -1):
        return "changed"
    current_ns = getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))
    recorded_ns = rec.get("mtime_ns")
    recorded_seconds = rec.get("mtime")
    if recorded_ns is not None and recorded_ns != current_ns:
        return "changed"
    if recorded_ns is None and recorded_seconds is not None and int(st.st_mtime) != recorded_seconds:
        return "changed"
    expected = rec.get("fingerprint")
    if not expected:
        return "unknown"
    actual = raw_fingerprint(path, size_hint=st.st_size)
    if actual is None:
        return "unknown"
    if actual != expected:
        return "changed"
    # Legacy rows have only second-resolution mtime. Matching bytes cannot
    # recover the missing precision, so preserve unknown instead of asserting a full match.
    if recorded_ns is None:
        return "unknown"
    return "unchanged"


__all__ = ("DEFAULT_CONTENT_CAP_MB", "raw_fingerprint", "file_matches_record", "file_record_state")
