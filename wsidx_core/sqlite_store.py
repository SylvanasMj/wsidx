"""Single-current-index storage using SQLite's rollback journal."""

from contextlib import ExitStack, closing, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from functools import cached_property
from heapq import nlargest
import json
import os
import re
import sqlite3
from typing import NamedTuple
from uuid import uuid4

from wsidx_core.contracts import IndexBusyError, STALE_PROBE_N
from wsidx_core.filesystem_paths import sqlite_uri
from wsidx_core.sqlite_facts import EncodedFacts, FACT_KINDS, pack_json as _pack


APPLICATION_ID = 0x57534958
SCHEMA_VERSION = 3
_REVISION = re.compile(r"g(\d+)-[0-9a-f]{12}")
EDGE_SOURCE_INDEX = 'CREATE INDEX IF NOT EXISTS edge_source ON edges("from")'
_READ_CACHE = ContextVar("sqlite_read_cache", default=None)
SCHEMA = (
    """CREATE TABLE state (
        slot INTEGER PRIMARY KEY CHECK (slot=1), revision TEXT NOT NULL,
        meta TEXT NOT NULL, facts_header TEXT, reported INTEGER NOT NULL,
        probe_paths TEXT NOT NULL)""",
    """CREATE TABLE files (
        path TEXT PRIMARY KEY, folded TEXT, basename TEXT,
        position INTEGER, payload TEXT NOT NULL) WITHOUT ROWID""",
    "CREATE INDEX exact_path ON files(folded)",
    "CREATE INDEX exact_name ON files(basename)",
    """CREATE TABLE edges (
        "from" TEXT, "to" TEXT, form TEXT, payload TEXT NOT NULL,
        PRIMARY KEY ("to", "from", form)) WITHOUT ROWID""",
    EDGE_SOURCE_INDEX,
    """CREATE TABLE anchors (
        "from" TEXT, form TEXT, token TEXT, payload TEXT NOT NULL,
        PRIMARY KEY ("from", form, token)) WITHOUT ROWID""",
    """CREATE TABLE facts (
        kind TEXT, path TEXT, payload TEXT NOT NULL,
        PRIMARY KEY (kind, path)) WITHOUT ROWID""",
)


@dataclass(frozen=True)
class Family:
    table: str
    key: tuple
    count: str
    section: str


FILES = Family("files", ("path",), "files", "manifest")
EDGES = Family("edges", ("from", "to", "form"), "edges", "edges")
ANCHORS = Family("anchors", ("from", "form", "token"), "external_anchors", "anchors")


@dataclass(frozen=True)
class SqliteDelta:
    revision: str
    connection_version: tuple[sqlite3.Connection, int] | None
    prior_facts: dict | EncodedFacts
    changes: dict


_NEAREST = "json_extract(payload,'$.nearest')"
_RESOLUTION = "json_extract(payload,'$.resolution')"
_HINT = "COALESCE(json_extract(payload,'$.tie_break')='indegree-prior',0)"
_RANK_FIELDS = f'''"from","to",form,json_extract(payload,'$.token'),{_NEAREST},{_HINT}'''


class EdgeDecision(NamedTuple):
    source: str
    target: str
    form: str
    token: str
    nearest: bool
    hinted: bool

    @property
    def group(self):
        return self.source, self.token, self.form

    @classmethod
    def from_edge(cls, edge):
        return cls(edge["from"], edge["to"], edge["form"], edge["token"],
                   edge["nearest"], edge.get("tie_break") == "indegree-prior")


def _sqlite_error(exc):
    code = getattr(exc, "sqlite_errorcode", 0) & 255
    if code in (5, 6) or str(exc).lower() in ("database is locked", "database table is locked"):
        return IndexBusyError("索引事务暂时被占用，请重试")
    return ValueError(f"SQLite 索引不可用：{exc}")


def _path_order(row):
    normalized = os.path.normcase(row["path"]).replace("\\", "/")
    return tuple(normalized.split("/")[:-1]), normalized


def _validate_schema(connection):
    app_id = connection.execute("PRAGMA application_id").fetchone()[0]
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if (app_id, version) != (APPLICATION_ID, SCHEMA_VERSION):
        raise ValueError("SQLite 索引格式不匹配")


@contextmanager
def cache_index_reads(cache):
    token = _READ_CACHE.set(cache)
    try:
        yield
    finally:
        _READ_CACHE.reset(token)


class Snapshot:
    def __init__(self, database, connection):
        self.database = database
        self._connection = connection
        self.data_version = None
        row = connection.execute("SELECT revision,meta,facts_header,reported,probe_paths FROM state WHERE slot=1").fetchone()
        if row is None:
            raise ValueError("SQLite 索引缺少已提交的状态")
        self.revision, metadata, self._header, self._reported, probe_paths = row
        self.meta = json.loads(metadata)
        self._probe_paths = json.loads(probe_paths)
        match = _REVISION.fullmatch(self.revision) if isinstance(self.revision, str) else None
        if (not isinstance(self.meta, dict) or type(self.meta.get("generation")) is not int
                or match is None or match[1] != str(self.meta["generation"])
                or type(self.meta.get("files")) is not int
                or not isinstance(self._probe_paths, list)
                or len(self._probe_paths) != min(STALE_PROBE_N, self.meta.get("files", -1))):
            raise ValueError("SQLite 索引提交状态不完整")

    @property
    def tracked(self):
        return self._header is not None

    def write_delta(self, prior_facts, *, files, edges, anchors):
        version = (self._connection, self.data_version) if self.data_version is not None else None
        return SqliteDelta(self.revision, version, prior_facts, {"manifest": files, "edges": edges, "anchors": anchors})

    def cached(self, operation, arguments, load):
        """Return read-only data from this pinned, published revision."""
        cache = _READ_CACHE.get()
        if cache is None:
            return load()
        return cache.read(os.fspath(self.database), self.revision, operation, arguments, load)

    def _records(self, statement, parameters=()):
        for payload, in self._query_rows(statement, parameters):
            yield json.loads(payload)

    def manifest(self):
        if self._reported:
            return sorted(self._records("SELECT payload FROM files"), key=_path_order)
        # On a whole build, position is a dense ordinal. Place rows directly
        # instead of asking SQLite to sort the entire JSON payload through a
        # temporary B-tree.
        records = [None] * self.meta["files"]
        try:
            for position, payload in self._connection.execute("SELECT position,payload FROM files"):
                if type(position) is not int or not 0 <= position < len(records) or records[position] is not None:
                    raise ValueError("SQLite 文件清单的顺序记录无效")
                records[position] = json.loads(payload)
        except sqlite3.Error as exc:
            raise _sqlite_error(exc) from exc
        if None in records:
            raise ValueError("SQLite 文件清单缺少记录")
        return records

    def probe_manifest(self):
        return self.cached("probe-manifest", (), self._probe_manifest)

    def _probe_manifest(self):
        if not self._probe_paths:
            return []
        values = ",".join("?" for _ in self._probe_paths)
        rows = {row["path"]: row for row in self._records(
            f"SELECT payload FROM files WHERE path IN ({values})", self._probe_paths)}
        return [rows[path] for path in self._probe_paths]

    def context_manifest(self):
        """Read the file fields needed by context without decoding whole records."""
        try:
            rows = self._connection.execute("""
                SELECT path,json_extract(payload,'$.kind'),
                       CASE WHEN json_type(payload,'$.head') IS NULL THEN ''
                            ELSE json_extract(payload,'$.head') END
                FROM files
            """)
            return [{"path": path, "kind": kind, "head": head} for path, kind, head in rows]
        except sqlite3.Error as exc:
            if "no such function" in str(exc).lower():
                return self.manifest()
            raise _sqlite_error(exc) from exc

    def exact(self, value, field):
        column = "folded" if field == "path" else "basename"
        return list(self._records(f"SELECT payload FROM files WHERE {column}=?", (value,)))

    def file(self, path):
        return next(self._records("SELECT payload FROM files WHERE path=?", (path,)), None)

    def _edge_rows(self, statement, parameters):
        for source, destination, form, payload in self._query_rows(statement, parameters):
            yield {"from": source, "to": destination, "form": form, **json.loads(payload)}

    def edges(self, target=None, *, source=None, form=None, limit=None, offset=0):
        constraints = [(column, value) for column, value in (("to", target), ("from", source), ("form", form))
                       if value is not None]
        condition = "WHERE " + " AND ".join(f'"{column}"=?' for column, _ in constraints) if constraints else ""
        parameters = tuple(value for _, value in constraints)
        statement = f'SELECT "from","to",form,payload FROM edges {condition} ORDER BY "to","from",form'
        if limit is not None:
            statement += " LIMIT ? OFFSET ?"
            parameters += (limit, offset)
        return self._edge_rows(statement, parameters)

    def _count(self, statement, parameters=()):
        try:
            return self._connection.execute(statement, parameters).fetchone()[0]
        except sqlite3.Error as exc:
            raise _sqlite_error(exc) from exc

    def edge_count(self, target):
        return self._count('SELECT COUNT(*) FROM edges WHERE "to"=?', (target,))

    def edge_counts(self, targets):
        counts = {}
        for slots, paths in _source_batches(targets):
            query = f'SELECT "to", COUNT(*) FROM edges WHERE "to" IN ({slots}) GROUP BY "to"'
            counts.update(self._query_rows(query, paths))
        return counts

    def edge_item(self, target, source, form):
        return 1 + self._count('SELECT COUNT(*) FROM edges WHERE "to"=? AND ("from",form) < (?,?)',
                               (target, source, form))

    def relation_totals(self):
        return (self._count("SELECT COUNT(*) FROM edges"), self._count("SELECT COUNT(*) FROM anchors"))

    def outgoing(self, sources):
        for placeholders, paths in _source_batches(sources):
            yield from self._edge_rows(f'SELECT "from","to",form,payload FROM edges WHERE "from" IN ({placeholders})',
                                       paths)

    @cached_property
    def _has_json(self):
        try:
            self._connection.execute("SELECT json_extract('{}','$.token')").fetchone()
            return True
        except sqlite3.OperationalError as exc:
            if "no such function" not in str(exc).lower():
                raise _sqlite_error(exc) from exc
            return False

    def _query_rows(self, query, args=()):
        try:
            yield from self._connection.execute(query, args)
        except sqlite3.Error as exc:
            raise _sqlite_error(exc) from exc

    @staticmethod
    def _edge_group_filters(groups):
        keys = sorted(groups)
        for pos in range(0, len(keys), 200):
            batch = keys[pos:pos + 200]
            sources = sorted({source for source, _, _ in batch})
            source_slots = ",".join("?" for _ in sources)
            group_slots = ",".join("(?,?,?)" for _ in batch)
            where = (f'''"from" IN ({source_slots}) AND ("from",json_extract(payload,'$.token'),form) '''
                     f'''IN (VALUES {group_slots})''')
            yield where, (*sources, *(part for key in batch for part in key))

    def edge_groups(self, groups):
        if not groups:
            return
        if not self._has_json:
            for edge in self.outgoing({source for source, _, _ in groups}):
                if (edge["from"], edge["token"], edge["form"]) in groups:
                    yield edge
            return
        for where, args in self._edge_group_filters(groups):
            yield from self._edge_rows(f'SELECT "from","to",form,payload FROM edges WHERE {where}', args)

    def incoming_rank_dependencies(self, degree_targets, fingerprint_targets):
        for target in sorted(degree_targets | fingerprint_targets):
            degree, fingerprint = target in degree_targets, target in fingerprint_targets
            if self._has_json:
                query = f'''SELECT {_RANK_FIELDS} FROM edges WHERE "to"=? AND
                           ((? AND {_RESOLUTION}='ambiguous') OR
                            (? AND {_RESOLUTION}!='unique' AND {_NEAREST}))'''
                yield from (EdgeDecision(*row) for row in self._query_rows(query, (target, degree, fingerprint)))
            else:
                for edge in self.edges(target):
                    if ((degree and edge["resolution"] == "ambiguous")
                            or (fingerprint and edge["resolution"] != "unique" and edge["nearest"])):
                        yield EdgeDecision.from_edge(edge)

    def group_decisions(self, groups, *, winners_only=False):
        if not groups:
            return
        if not self._has_json:
            for edge in self.edge_groups(groups):
                row = EdgeDecision.from_edge(edge)
                if not winners_only or (row.nearest and row.hinted):
                    yield row
            return
        test = f" AND {_NEAREST} AND {_HINT}" if winners_only else ""
        for where, args in self._edge_group_filters(groups):
            query = f"SELECT {_RANK_FIELDS} FROM edges WHERE {where}{test}"
            yield from (EdgeDecision(*row) for row in self._query_rows(query, args))

    def edge_page(self, target, limit, *, offset=0):
        if 0 < limit <= 512:
            return self.cached("edge-page", (target, limit, offset), lambda: self._edge_page(target, limit, offset))
        return self._edge_page(target, limit, offset)

    def _edge_page(self, target, limit, offset):
        # The count and rows come from the same pinned SQLite transaction.
        total = self.edge_count(target)
        if offset >= total:
            return [], total
        return list(self.edges(target, limit=min(limit, total - offset), offset=offset)), total

    def edge_endpoints(self):
        try:
            yield from self._connection.execute('SELECT "from","to" FROM edges')
        except sqlite3.Error as exc:
            raise _sqlite_error(exc) from exc

    def anchors(self, sources=None):
        if sources is None:
            yield from self._records('SELECT payload FROM anchors ORDER BY "from",form,token')
        else:
            for placeholders, paths in _source_batches(sources):
                yield from self._records(f'SELECT payload FROM anchors WHERE "from" IN ({placeholders})', paths)

    def _fact_header(self):
        if not self.tracked:
            raise FileNotFoundError("SQLite 索引没有项目维护记录")
        return json.loads(self._header)

    def _fact_rows(self):
        return self._query_rows("SELECT kind,path,payload FROM facts")

    def dependency_facts(self):
        facts = self._fact_header()
        facts.update({kind: {} for kind in FACT_KINDS})
        for kind, path, payload in self._fact_rows():
            facts[kind][path] = json.loads(payload)
        return facts

    def encoded_dependency_facts(self):
        header = self._fact_header()
        rows = {kind: {} for kind in FACT_KINDS}
        for kind, path, payload in self._fact_rows():
            if not isinstance(payload, str):
                raise ValueError("SQLite 维护记录不是文本")
            rows[kind][path] = payload
        return EncodedFacts(header, rows)

    @staticmethod
    def pack_dependencies(facts):
        return (_pack(facts, canonical=True) + "\n").encode("utf-8")

    def dependencies(self):
        return self.pack_dependencies(self.dependency_facts())


def _begin_snapshot(database, db):
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    _validate_schema(db)
    return Snapshot(database, db)


@contextmanager
def open_snapshot(database, *, maintenance=None):
    """Keep all reads on the same transaction until the view is released."""
    if maintenance is not None:
        try:
            db = maintenance.connection(database)
            try:
                view = _begin_snapshot(database, db)
                view.data_version = db.execute("PRAGMA data_version").fetchone()[0]
                yield view
            finally:
                db.rollback()
                db.execute("PRAGMA query_only=OFF")
        except sqlite3.Error as exc:
            raise _sqlite_error(exc) from exc
        return
    with ExitStack() as resources:
        for mode in ("ro", "rw"):
            db = None
            try:
                db = sqlite3.connect(sqlite_uri(database, mode), uri=True, timeout=0.5)
                view = _begin_snapshot(database, db)
            except sqlite3.Error as exc:
                if db is not None:
                    db.close()
                # The pager needs write access once to recover an interrupted
                # transaction. Query SQL stays read-only during that recovery.
                journal = database.with_name(database.name + "-journal")
                if mode == "ro" and journal.is_file() and "readonly" in str(exc).lower():
                    continue
                raise _sqlite_error(exc) from exc
            except BaseException:
                if db is not None:
                    db.close()
                raise
            resources.callback(db.close)
            yield view
            return


def _key(family, row):
    return tuple(row[name] for name in family.key)


def _source_batches(sources):
    paths = sorted(sources)
    for position in range(0, len(paths), 500):
        batch = paths[position:position + 500]
        yield ",".join("?" for _ in batch), batch


def _row_values(family, position, row):
    key = _key(family, row)
    if family is FILES:
        path = row["path"].casefold()
        return (*key, path, path.rsplit("/", 1)[-1], position, _pack(row))
    payload = {name: value for name, value in row.items() if name not in EDGES.key} if family is EDGES else row
    return (*key, _pack(payload))


def _write_records(db, family, rows, changes, before, after):
    wanted = None
    deleted = 0
    if changes is None:
        deleted = db.execute(f"DELETE FROM {family.table}").rowcount
    else:
        def keys(which):
            return {(key,) if family is FILES else tuple(key) for key in changes[which]}

        added, changed, removed = keys("added"), keys("changed"), keys("removed")
        if before + len(added) - len(removed) != after:
            raise ValueError(f"索引差量计数不匹配：{family.table}")
        where = " AND ".join(f'"{column}"=?' for column in family.key)
        deleted = db.executemany(f"DELETE FROM {family.table} WHERE {where}", sorted(removed | changed)).rowcount
        if deleted != len(removed) + len(changed):
            raise ValueError(f"待更新记录与当前索引不匹配：{family.table}")
        wanted = added | changed
        if not wanted:
            return {"inserted": 0, "deleted": deleted}
    values = (_row_values(family, position, row) for position, row in enumerate(rows)
              if wanted is None or _key(family, row) in wanted)
    placeholders = "?,?,?,?,?" if family is FILES else "?,?,?,?"
    written = db.executemany(f"INSERT INTO {family.table} VALUES ({placeholders})", values).rowcount
    if written != (after if wanted is None else len(wanted)):
        raise ValueError(f"写入数与索引计数不匹配：{family.table}")
    return {"inserted": written, "deleted": deleted}


def _write_facts(db, facts, prior):
    if prior is None:
        db.execute("DELETE FROM facts")
        prior = {}
    encoded = isinstance(facts, EncodedFacts)
    modified = None
    if encoded:
        if isinstance(prior, EncodedFacts):
            modified = facts.modified
        facts = facts.rows
        prior = prior.rows if isinstance(prior, EncodedFacts) else prior
    changes = {}
    for kind in FACT_KINDS:
        before, after = prior.get(kind, {}), facts.get(kind, {})
        candidates = sorted(modified[kind] & after.keys()) if modified is not None else after
        removed = (modified[kind] if modified is not None else before.keys()) - after.keys()
        db.executemany("DELETE FROM facts WHERE kind=? AND path=?", ((kind, path) for path in sorted(removed)))
        stored = db.executemany("INSERT OR REPLACE INTO facts VALUES (?,?,?)", (
            (kind, path, after[path] if encoded else _pack(after[path]))
            for path in candidates if path not in before or before[path] != after[path]
        )).rowcount
        changes[kind] = {"upserted": stored, "deleted": len(removed)}
    return changes


def publish(database, files, edges, anchors, meta, *, new=False, facts=None, delta=None, maintenance=None):
    """Apply one complete baseline or the verified project diff in one transaction."""
    facts = facts or {}
    revision = f"g{meta['generation']}-{uuid4().hex[:12]}"
    header = (facts.header if isinstance(facts, EncodedFacts)
              else {key: value for key, value in facts.items() if key not in FACT_KINDS})
    head = _pack(header) if facts else None
    probe = [row["path"] for row in nlargest(STALE_PROBE_N, files.values(), key=lambda row: row.get("mtime", 0))]
    uri = sqlite_uri(database, "rwc" if new else "rw")
    try:
        connection = (nullcontext(maintenance.connection(database)) if maintenance is not None else
                      closing(sqlite3.connect(uri, uri=True, timeout=0.5)))
        with connection as db:
            if new:
                db.execute("PRAGMA page_size=4096")
            if db.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
                raise ValueError("SQLite 索引需要 DELETE 回滚日志模式")
            db.execute("PRAGMA synchronous=EXTRA")
            with db:
                db.execute("BEGIN IMMEDIATE")
                version = db.execute("PRAGMA data_version").fetchone()[0] if maintenance is not None else None
                before = {}
                if new:
                    for statement in SCHEMA:
                        db.execute(statement)
                    db.execute(f"PRAGMA application_id={APPLICATION_ID}")
                    db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                else:
                    _validate_schema(db)
                    current = Snapshot(database, db)
                    before = current.meta
                    if (meta["generation"] <= before["generation"]
                            or (delta is not None and current.revision != delta.revision)):
                        raise IndexBusyError("准备批次期间索引已更新，请重新读取后重试")
                    if delta is not None and maintenance is not None and (db, version) != delta.connection_version:
                        raise IndexBusyError("准备批次期间 SQLite 已被其他连接修改，请重新核验")
                    db.execute(EDGE_SOURCE_INDEX)
                changes = {family.section: _write_records(
                    db, family, rows, delta.changes[family.section] if delta is not None else None,
                    before.get(family.count, 0), meta[family.count])
                    for family, rows in ((FILES, files.values()), (EDGES, edges), (ANCHORS, anchors))}
                changes["maintenance"] = _write_facts(db, facts, delta.prior_facts if delta is not None else None)
                db.execute("INSERT OR REPLACE INTO state VALUES (1,?,?,?,?,?)",
                           (revision, _pack(meta), head, delta is not None, _pack(probe)))
            if maintenance is not None:
                maintenance.remember(revision, version, facts, files,
                                     previous_revision=delta.revision if delta is not None else None,
                                     file_changes=delta.changes["manifest"] if delta is not None else None)
    except sqlite3.Error as exc:
        raise _sqlite_error(exc) from exc
    return revision, changes
