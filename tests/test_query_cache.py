"""Check cache value, memory pressure, and fresh evidence across SQLite revisions."""

import os
from pathlib import Path
import unittest
from unittest.mock import patch

from test_correctness_milestone import make_workspace, run_cli
from wsidx_core import query_cache
from wsidx_core.memory_budget import MIB
from wsidx_core.sqlite_store import cache_index_reads
from wsidx_core.workflow import supplement


class QueryCacheTests(unittest.TestCase):
    def setUp(self):
        self.available = 52 * 1024 * MIB
        self.time = 10**9
        clock = patch.object(query_cache, "perf_counter_ns", lambda: self.time)
        clock.start()
        self.addCleanup(clock.stop)

    def cache(self, mode):
        cache = query_cache.QueryCache(mode, lambda: (64 * 1024 * MIB, self.available))
        cache.refresh_budget()
        return cache

    def read(self, cache, name, *, database="index.sqlite3", revision="g1", size=1024, cost=1):
        def load():
            self.time += cost * 10**6
            return bytes(size)

        return cache.read(database, revision, "example", (name,), load)

    def warm(self, cache, name, **options):
        for _ in range(2):
            self.read(cache, name, **options)

    def test_priority_uses_latency_and_resident_size_when_replacing(self):
        cache = self.cache("16")
        self.warm(cache, "frequent", size=6 * MIB, cost=9)
        self.warm(cache, "medium", size=7 * MIB, cost=4)
        self.warm(cache, "slow-for-its-size", size=5 * MIB, cost=1)
        self.assertEqual(0, cache.status()["evictions"])
        self.warm(cache, "valuable", size=4 * MIB, cost=12)
        self.assertEqual(1, cache.status()["evictions"])
        self.assertLessEqual(cache.status()["retained_bytes_estimate"], 16 * MIB)
        before = cache.status()["hits"]
        self.read(cache, "frequent", size=6 * MIB, cost=9)
        self.read(cache, "valuable", size=4 * MIB, cost=12)
        self.read(cache, "medium", size=7 * MIB, cost=4)
        self.assertEqual(before + 2, cache.status()["hits"])

    def test_auto_grows_with_reuse_drops_under_pressure_and_recovers_with_delay(self):
        cache = self.cache("auto")
        self.assertEqual(16, cache.status()["budget_mib"])
        for i in range(7):
            self.warm(cache, str(i), size=6 * MIB, cost=5)
        self.assertEqual(64, cache.status()["budget_mib"])
        self.assertGreater(cache.status()["retained_bytes_estimate"], 32 * MIB)
        self.available = 1800 * MIB
        cache.refresh_budget()
        self.assertEqual(32, cache.status()["budget_mib"])
        self.assertLessEqual(cache.status()["retained_bytes_estimate"], 32 * MIB)
        self.available = 1200 * MIB
        cache.refresh_budget()
        self.assertEqual((0, 0), (cache.status()["budget_mib"], cache.status()["retained_bytes_estimate"]))
        self.available = 52 * 1024 * MIB
        cache.refresh_budget()
        self.assertEqual(0, cache.status()["budget_mib"])
        cache.refresh_budget()
        self.assertEqual(16, cache.status()["budget_mib"])

    def test_revision_and_database_scopes_are_independent(self):
        cache = self.cache("16")
        self.warm(cache, "target")
        self.warm(cache, "target", database="other.sqlite3")
        self.assertEqual(2, cache.status()["entries"])
        self.assertEqual(2048, len(self.read(cache, "target", revision="g2", size=2048)))
        self.assertEqual(1, cache.status()["revision_invalidations"])
        self.assertEqual(0, cache.status()["hits"])
        self.read(cache, "target", database="other.sqlite3")
        self.assertEqual(1, cache.status()["hits"])

    def test_off_and_unavailable_memory_do_not_admit(self):
        for cache in (self.cache("off"), query_cache.QueryCache("128", lambda: None)):
            cache.refresh_budget()
            self.warm(cache, "target")
            self.assertEqual(0, cache.status()["entries"])
            self.assertEqual(0, cache.status()["budget_mib"])


class QueryCacheFreshnessTests(unittest.TestCase):
    def test_index_cache_keeps_same_size_restored_mtime_edit_visible(self):
        scratch = make_workspace()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name).resolve()
        core = root / "core.py"
        core.write_bytes(b"def price():\n    return 100\n")
        (root / "caller.py").write_bytes(b"from core import price\n")
        code, records, _ = run_cli(root, "project", "enable", "--storage", "sqlite")
        self.assertEqual(0, code, records)
        cache = query_cache.QueryCache("16", lambda: (16 * 1024 * MIB, 8 * 1024 * MIB))
        cache.refresh_budget()

        def unused_panel(*args):
            self.fail(args)

        def impact():
            return supplement(root, ".:core.py", "impact", 10, unused_panel, via="caller.py")

        from wsidx_core import workflow
        actual = workflow._scoped_index_relations
        clock = [0]

        def counted(*args):
            clock[0] += 4_000_000
            return actual(*args)

        with patch.object(workflow, "_scoped_index_relations", counted), \
                patch.object(query_cache, "perf_counter_ns", lambda: clock[0]), cache_index_reads(cache):
            baseline = impact()
            self.assertEqual("ready", baseline["state"])
            self.assertEqual(baseline, impact())
            self.assertEqual(baseline, impact())
            self.assertGreater(cache.status()["hits"], 0)
            old = core.stat()
            core.write_bytes(b"def price():\n    return 101\n")
            os.utime(core, ns=(old.st_atime_ns, old.st_mtime_ns))
            self.assertEqual("stale", impact()["state"])
            code, records, _ = run_cli(root, "project", "update", "core.py")
            self.assertEqual(0, code, records)
            current = impact()
            self.assertEqual("ready", current["state"])
            self.assertNotEqual(baseline["reference_page"]["generation_id"],
                                current["reference_page"]["generation_id"])
            self.assertGreater(cache.status()["revision_invalidations"], 0)
