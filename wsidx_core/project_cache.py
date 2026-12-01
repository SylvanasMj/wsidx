"""Bounded cache for one decoded, digest-verified maintenance sidecar."""

import json

from wsidx_core.memory_budget import MIB, retained_size


MAX_BYTES = 8 * MIB
MAX_SERIALIZED_BYTES = MIB


class ProjectFactsCache:
    def __init__(self):
        self.digest = None
        self.facts = None
        self.bytes = 0
        self.hits = 0
        self.misses = 0

    def remember(self, digest, facts, serialized_bytes):
        size = retained_size(facts, MAX_BYTES) if serialized_bytes <= MAX_SERIALIZED_BYTES else MAX_BYTES + 1
        if size <= MAX_BYTES:
            self.digest, self.facts, self.bytes = digest, facts, size
        else:
            self.digest, self.facts, self.bytes = None, None, 0

    def decode(self, digest, data):
        # The caller checks this digest against the sidecar and the published metadata.
        if digest == self.digest:
            self.hits += 1
            return self.facts
        self.misses += 1
        facts = json.loads(data)
        self.remember(digest, facts, len(data))
        return facts

    def status(self):
        return {"mode": "light", "hits": self.hits, "misses": self.misses,
                "retained_bytes": self.bytes, "limit_bytes": MAX_BYTES,
                "serialized_limit_bytes": MAX_SERIALIZED_BYTES}
