"""Canonical SQLite maintenance rows and an editable view for one update batch."""

from collections.abc import MutableMapping
from dataclasses import dataclass
from hashlib import sha256
import json
from json.encoder import encode_basestring
from struct import pack


FACT_KINDS = ("lookups", "initializers", "python")
ROWS_DIGEST = "project_facts_rows_v1_sha256"


def pack_json(value, *, canonical=False):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=canonical)


def _encode_row(value):
    return pack_json(sorted(value) if isinstance(value, set) else value, canonical=True)


class FactRows(MutableMapping):
    """Read stored values lazily and track replacements without editing the baseline."""

    def __init__(self, encoded):
        self._encoded = encoded
        self._updated = {}
        self._removed = set()

    def __getitem__(self, path):
        if path in self._updated:
            return self._updated[path]
        if path in self._removed:
            raise KeyError(path)
        return json.loads(self._encoded[path])

    def __setitem__(self, path, value):
        self._removed.discard(path)
        self._updated[path] = value

    def __delitem__(self, path):
        if path not in self:
            raise KeyError(path)
        self._updated.pop(path, None)
        if path in self._encoded:
            self._removed.add(path)

    def __iter__(self):
        yield from (path for path in self._encoded if path not in self._removed)
        yield from (path for path in self._updated if path not in self._encoded)

    def __len__(self):
        return len(self._encoded) - len(self._removed) + sum(path not in self._encoded for path in self._updated)

    def __contains__(self, path):
        return path in self._updated or (path in self._encoded and path not in self._removed)

    def copy(self):
        clone = FactRows(self._encoded)
        clone._updated = self._updated.copy()
        clone._removed = self._removed.copy()
        return clone

    def encoded(self):
        result = self._encoded.copy()
        for path in self._removed:
            del result[path]
        result.update((path, _encode_row(value)) for path, value in self._updated.items())
        return result

    def modified_paths(self):
        return self._updated.keys() | self._removed

    def relevant_lookups(self, pairs):
        # A verified lookup row is a compact JSON array of pairs. Check
        # candidate rows by exact membership after decoding them.
        if len(pairs) > 12:
            yield from self.items()
            return
        needles = tuple(pack_json(pair) for pair in sorted(pairs))
        for path in self:
            if path in self._updated or any(needle in self._encoded[path] for needle in needles):
                yield path, self[path]


@dataclass
class EncodedFacts:
    header: dict
    rows: dict
    modified: dict | None = None

    @classmethod
    def from_facts(cls, facts):
        rows = {}
        modified = {}
        for kind in FACT_KINDS:
            group = facts[kind]
            if isinstance(group, FactRows):
                rows[kind] = group.encoded()
                modified[kind] = group.modified_paths()
            else:
                rows[kind] = {path: _encode_row(value) for path, value in group.items()}
        header = {key: value for key, value in facts.items() if key not in FACT_KINDS}
        return cls(header, rows, modified if len(modified) == len(rows) else None)

    def views(self):
        return self.header | {kind: FactRows(group) for kind, group in self.rows.items()}

    def digests(self):
        if not isinstance(self.header, dict) or self.header.keys() & self.rows.keys():
            raise ValueError("SQLite 维护记录头部无效")
        logical = sha256(b"{")
        framed = sha256(b"wsidx.sqlite-facts.v1\0")
        for index, key in enumerate(sorted(self.header.keys() | self.rows.keys())):
            field = encode_basestring(key).encode("utf-8") + b":"
            logical.update((b"," if index else b"") + field)
            framed.update(field)
            if key in self.header:
                value = pack_json(self.header[key], canonical=True).encode("utf-8")
                logical.update(value)
                framed.update(b"H" + pack(">Q", len(value)))
                framed.update(value)
                continue
            group = self.rows[key]
            logical.update(b"{")
            framed.update(b"G" + pack(">Q", len(group)))
            for position, (path, payload) in enumerate(sorted(group.items())):
                path_bytes = encode_basestring(path).encode("utf-8")
                value = payload.encode("utf-8")
                logical.update((b"," if position else b"") + path_bytes + b":")
                logical.update(value)
                # Keep the old JSON checksum and verify the row boundaries too.
                framed.update(pack(">QQ", len(path_bytes), len(value)))
                framed.update(path_bytes)
                framed.update(value)
            logical.update(b"}")
        logical.update(b"}\n")
        return logical.hexdigest(), framed.hexdigest()
