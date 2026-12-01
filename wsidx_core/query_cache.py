"""Bounded reuse of repeatable reads from an already pinned SQLite revision."""

from collections import OrderedDict
from dataclasses import dataclass
from threading import Lock
from time import perf_counter_ns

from wsidx_core.memory_budget import MIB, physical_memory, retained_size


TIERS = (0, 16, 32, 64, 128)
MODES = ("off", "auto", *(str(tier) for tier in TIERS[1:]))
SAMPLE_SECONDS = 1
SAFETY_RESERVE = 1536 * MIB
HALF_LIFE_NS = 90 * 10**9
MAX_TRACKED = 1024
MAX_ENTRY_BYTES = 8 * MIB
ENTRY_OVERHEAD = 256


def _decay(age):
    return 2 ** (-age / HALF_LIFE_NS)


@dataclass(slots=True)
class _Access:
    when: int
    count: float
    cost: int

    def repeat(self, now, cost):
        return _Access(now, min(32, self.count * _decay(now - self.when) + 1),
                       min(self.cost, cost))


@dataclass(slots=True)
class _Entry:
    value: object
    size: int
    access: _Access
    admission: int

    def weight(self, now, hit_cost):
        return ((self.access.count * max(0, self.access.cost - hit_cost)
                 * _decay(now - self.access.when) - self.admission) / self.size)


class QueryCache:
    """Cache immutable-by-convention index data. Live checks remain with callers."""

    def __init__(self, mode, memory=physical_memory):
        if mode not in MODES:
            raise ValueError(f"无效的查询缓存档位：{mode}")
        self.mode = mode
        self._memory = memory
        self._maximum = TIERS[-1] if mode == "auto" else (0 if mode == "off" else int(mode))
        self._lock = Lock()
        self._entries = {}
        self._recent = OrderedDict()
        self._revisions = OrderedDict()
        self._memory_sample = None
        self._ceiling = self._budget = self._recovery = 0
        self._ready = False
        self._bytes = self._peak_bytes = 0
        self._hits = self._misses = self._evictions = self._invalidations = 0
        self._hit_cost = self._saved_ns = 0

    def refresh_budget(self):
        if self.mode == "off":
            return
        sample = self._memory()
        ceiling = 0
        if sample is not None:
            total, available = sample
            if available >= SAFETY_RESERVE:
                ceiling = max(tier for tier in TIERS if tier <= min(
                    self._maximum, total // (400 * MIB), available // (50 * MIB)))
        with self._lock:
            self._memory_sample = sample
            if not self._ready or ceiling <= self._ceiling or self._recovery == ceiling:
                self._ready = True
                self._ceiling, self._recovery = ceiling, 0
                if self.mode != "auto":
                    self._budget = ceiling
                elif self._budget == 0:
                    self._budget = min(TIERS[1], ceiling)
                else:
                    self._budget = min(self._budget, ceiling)
                self._trim()
            else:
                self._recovery = ceiling

    def _drop(self, key):
        self._bytes -= self._entries.pop(key).size

    def _ranked(self, now):
        return sorted(self._entries, key=lambda key: self._entries[key].weight(now, self._hit_cost))

    def _trim(self):
        if self._budget == 0:
            self._evictions += len(self._entries)
            self._entries.clear()
            self._recent.clear()
            self._revisions.clear()
            self._bytes = 0
        elif self._bytes > self._budget * MIB:
            for key in self._ranked(perf_counter_ns()):
                self._drop(key)
                self._evictions += 1
                if self._bytes <= self._budget * MIB:
                    break

    def _revision(self, database, revision):
        old = self._revisions.get(database)
        if old is not None and old != revision:
            for key in [key for key in self._entries if key[0] == database]:
                self._drop(key)
                self._invalidations += 1
            for key in [key for key in self._recent if key[0] == database]:
                del self._recent[key]
        self._revisions[database] = revision
        self._revisions.move_to_end(database)
        if len(self._revisions) > MAX_TRACKED:
            self._revisions.popitem(last=False)

    def _admit(self, key, entry, now):
        needed = self._bytes + entry.size
        budget = self._budget
        if self.mode == "auto" and needed > budget * MIB and len(self._entries) < MAX_TRACKED:
            budget = next((tier for tier in TIERS if budget < tier <= self._ceiling
                           and needed <= tier * MIB), budget)
        victims = []
        if needed > budget * MIB or len(self._entries) >= MAX_TRACKED:
            weight = entry.weight(now, self._hit_cost)
            for victim in self._ranked(now):
                old = self._entries[victim]
                if old.weight(now, self._hit_cost) >= weight:
                    return
                victims.append(victim)
                needed -= old.size
                if needed <= budget * MIB:
                    break
        if needed > budget * MIB:
            return
        for victim in victims:
            self._drop(victim)
            self._evictions += 1
        self._budget = budget
        self._entries[key] = entry
        self._bytes += entry.size
        self._peak_bytes = max(self._peak_bytes, self._bytes)
        self._recent.pop(key, None)

    def read(self, database, revision, operation, arguments, load):
        key = database, revision, operation, arguments
        started = perf_counter_ns()
        with self._lock:
            enabled = self._budget > 0
            if enabled:
                self._revision(database, revision)
                if (entry := self._entries.get(key)) is not None:
                    now = perf_counter_ns()
                    cost = now - started
                    self._hits += 1
                    self._hit_cost = (7 * self._hit_cost + cost) // 8
                    self._saved_ns += max(0, entry.access.cost - cost)
                    entry.access = entry.access.repeat(now, entry.access.cost)
                    return entry.value
                self._misses += 1
        if not enabled:
            return load()

        began = perf_counter_ns()
        value = load()
        cost = perf_counter_ns() - began
        with self._lock:
            if self._budget == 0 or self._revisions.get(database) != revision or key in self._entries:
                return value
            previous = self._recent.pop(key, None)
            now = perf_counter_ns()
            access = _Access(now, 1, cost) if previous is None else previous.repeat(now, cost)
            self._recent[key] = access
            if len(self._recent) > MAX_TRACKED:
                self._recent.popitem(last=False)
            useful = access.count >= 1.5 and access.cost > max(20_000, self._hit_cost)
        if useful:
            size = retained_size((key, value), MAX_ENTRY_BYTES) + ENTRY_OVERHEAD
            sized = perf_counter_ns()
            entry = _Entry(value, size, access, sized - now)
            with self._lock:
                if (self._revisions.get(database) == revision and key not in self._entries
                        and size <= min(MAX_ENTRY_BYTES, self._budget * MIB)
                        and entry.weight(sized, self._hit_cost) > 0):
                    self._admit(key, entry, sized)
        return value

    def status(self):
        with self._lock:
            return {
                "mode": self.mode, "budget_mib": self._budget, "ceiling_mib": self._ceiling,
                "available_mib": self._memory_sample[1] // MIB if self._memory_sample else None,
                "entries": len(self._entries), "retained_bytes_estimate": self._bytes,
                "peak_retained_bytes_estimate": self._peak_bytes,
                "hits": self._hits, "misses": self._misses, "evictions": self._evictions,
                "revision_invalidations": self._invalidations,
                "estimated_saved_ms": round(self._saved_ns / 10**6, 3),
            }
