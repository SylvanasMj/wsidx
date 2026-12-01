"""Reuse a verified baseline across transactions of one SQLite watcher."""

import sqlite3

from wsidx_core.filesystem_paths import sqlite_uri
from sys import getsizeof

from wsidx_core.memory_budget import MIB, physical_memory, retained_size
from wsidx_core.sqlite_facts import EncodedFacts


MAX_RETAINED = 32 * MIB


def _stamp(path):
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _limit():
    memory = physical_memory()
    return (min(MAX_RETAINED, memory[0] // 400, memory[1] // 50)
            if memory is not None and memory[1] >= 1536 * MIB else 0)


class MaintenanceSession:
    def __init__(self):
        self._database = None
        self._connection = None
        self._stamp = None
        self._verified = None

    def close(self):
        if self._connection is not None:
            self._connection.close()
        self._database = self._connection = self._stamp = self._verified = None

    def connection(self, database):
        stamp = _stamp(database)
        if database != self._database or stamp != self._stamp:
            self.close()
            self._connection = sqlite3.connect(sqlite_uri(database, "rw"), uri=True, timeout=0.5)
            self._database, self._stamp = database, stamp
        return self._connection

    def verified(self, revision, version):
        if self._verified is not None:
            key, facts, manifest, _ = self._verified
            if key == (revision, version):
                return facts, manifest
            self._verified = None
        return None

    @property
    def retained_bytes(self):
        return self._verified[3] if self._verified is not None else 0

    def trim(self):
        if self._verified is not None and self.retained_bytes > _limit():
            self._verified = None

    @staticmethod
    def _size_after_change(prior, facts, files, file_changes, limit):
        _, old_facts, old_files, total = prior
        # Charge new objects and any container growth. Keeping the old charge
        # for removed objects is conservative when some references are shared.
        added = [facts.header]
        added.extend((path, files[path]) for kind in ("added", "changed") for path in file_changes[kind])
        growth = max(0, getsizeof(files) - getsizeof(old_files))
        for kind, paths in facts.modified.items():
            current = facts.rows[kind]
            added.extend((path, current[path]) for path in paths if path in current)
            growth += max(0, getsizeof(current) - getsizeof(old_facts.rows[kind]))
        return total + growth + retained_size(added, limit)

    def remember(self, revision, version, facts, files, *, previous_revision=None, file_changes=None):
        prior, self._verified = self._verified, None
        try:
            self._stamp = _stamp(self._database)
            limit = _limit()
            if not limit or not isinstance(facts, EncodedFacts):
                return
            size = limit + 1
            if (prior is not None and prior[0] == (previous_revision, version)
                    and file_changes is not None and facts.modified is not None):
                size = self._size_after_change(prior, facts, files, file_changes, limit)
            if size > limit:
                size = retained_size((facts.header, facts.rows, files), limit)
            if size <= limit:
                self._verified = ((revision, version), EncodedFacts(facts.header, facts.rows), files, size)
        except (OSError, MemoryError):
            # The transaction has finished. Revalidate on the next update.
            self.close()
