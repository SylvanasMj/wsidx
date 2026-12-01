"""Resolve published indexes and route reads to the directory or SQLite store."""

from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
import io
import json
import os
import re
import shutil
import tempfile
import uuid
from pathlib import Path

from wsidx_core.atomic_file import retry_permission
from wsidx_core.contracts import (
    CURRENT_GENERATION_FILE,
    CURRENT_POINTER_SCHEMA,
    EDGE_FILE,
    GENERATED_ARTIFACTS,
    GENERATION_DIRNAME,
    INDEX_DIRNAME,
    IndexBusyError,
    OFFSET_FILE,
    OFFSET_SCHEMA,
    SQLITE_POINTER_SCHEMA,
)
from wsidx_core.filesystem_paths import workspace_path
from wsidx_core.text_reader import read_text


_GENERATION_ID = re.compile(r"g(\d+)-[0-9a-f]{12}")
_DATABASE_NAME = re.compile(r"index-[0-9a-f]{12}\.sqlite3")
_READ_SCOPE = ContextVar("index_read_scope", default=None)


@contextmanager
def index_read_scope(*, maintenance=None):
    """Pin one read transaction per database for the lifetime of a command."""
    with ExitStack() as resources:
        token = _READ_SCOPE.set((resources, {}, maintenance))
        try:
            yield
        finally:
            _READ_SCOPE.reset(token)


def close_index_reads():
    scope = _READ_SCOPE.get()
    if scope is not None:
        resources, views, _ = scope
        views.clear()
        resources.close()


def is_sqlite_index(index):
    return index is not None and not isinstance(index, (str, os.PathLike))


def index_base_dir(root):
    return os.path.join(workspace_path(root), INDEX_DIRNAME)


def _read_pointer(path):
    with io.open(path, encoding="utf-8-sig") as stream:
        return json.loads(stream.read() or "{}")


def _sqlite_database(base, pointer):
    name = pointer.get("database")
    if not isinstance(name, str) or not _DATABASE_NAME.fullmatch(name):
        raise ValueError("CURRENT.json 的 SQLite 索引文件名无效")
    path = Path(base) / name
    if path.resolve() != path:
        raise ValueError("SQLite 索引路径含重解析路径")
    return path


def _open_database(base, pointer):
    from wsidx_core.sqlite_store import open_snapshot

    scope = _READ_SCOPE.get()
    if scope is None:
        raise RuntimeError("读取 SQLite 索引需要一个索引读取作用域")
    resources, views, maintenance = scope
    database = _sqlite_database(base, pointer)
    if database not in views:
        views[database] = resources.enter_context(open_snapshot(database, maintenance=maintenance))
    return views[database]


def sqlite_database_at(root):
    """Return the database selected by CURRENT.json, when it selects SQLite."""
    base = index_base_dir(root)
    try:
        data = retry_permission(_read_pointer, os.path.join(base, CURRENT_GENERATION_FILE))
    except (FileNotFoundError, ValueError, RecursionError):
        return None
    if isinstance(data, dict) and data.get("schema") == SQLITE_POINTER_SCHEMA:
        return _sqlite_database(base, data)
    return None


def current_index_dir(root):
    """Resolve a published directory or open the current SQLite read view."""
    base = index_base_dir(root)
    pointer = os.path.join(base, CURRENT_GENERATION_FILE)
    if not os.path.lexists(pointer):
        generations = os.path.join(base, GENERATION_DIRNAME)
        has_generation_directory = False
        if os.path.isdir(generations):
            for name in os.listdir(generations):
                if not _GENERATION_ID.fullmatch(name):
                    continue
                candidate = os.path.join(generations, name)
                if os.path.isdir(candidate):
                    has_generation_directory = True
                    break
        if has_generation_directory:
            raise ValueError("CURRENT.json 缺失，但发现代际目录；查询已失败关闭。"
                             "如需恢复，请运行 `wsidx build --force`。")
        if os.path.isdir(base) and any(_DATABASE_NAME.fullmatch(name) for name in os.listdir(base)):
            raise ValueError("CURRENT.json 缺失，但发现 SQLite 索引；请显式选择存储格式重建。")
        return base
    try:
        data = retry_permission(_read_pointer, pointer)
    except Exception as exc:
        raise ValueError("当前索引指针无法解析：%s。查询已失败关闭；"
                         "如需恢复，请运行 `wsidx build --force`。" % exc)
    if not isinstance(data, dict):
        raise ValueError("当前索引指针必须是 JSON 对象。查询已失败关闭；"
                         "如需恢复，请运行 `wsidx build --force`。")
    if data.get("schema") == SQLITE_POINTER_SCHEMA:
        return _open_database(base, data)
    if data.get("schema") != CURRENT_POINTER_SCHEMA:
        raise ValueError("当前索引指针的 schema 无效。查询已失败关闭；"
                         "如需恢复，请运行 `wsidx build --force`。")
    generation = data.get("generation")
    if type(generation) is not int or generation < 0:
        raise ValueError("当前索引指针的 generation 无效。查询已失败关闭；"
                         "如需恢复，请运行 `wsidx build --force`。")
    generation_id = data.get("generation_id")
    generation_match = (_GENERATION_ID.fullmatch(generation_id)
                        if isinstance(generation_id, str) else None)
    if generation_match is None:
        raise ValueError("当前索引指针的 generation_id 无效。查询已失败关闭；"
                         "如需恢复，请运行 `wsidx build --force`。")
    if generation_match.group(1) != str(generation):
        raise ValueError("当前索引指针的 generation 与 generation_id 不一致。"
                         "查询已失败关闭；如需恢复，请运行 `wsidx build --force`。")
    active = os.path.join(base, GENERATION_DIRNAME, generation_id)
    missing = [name for name in GENERATED_ARTIFACTS if not os.path.isfile(os.path.join(active, name))]
    if missing:
        raise ValueError("当前代际产物不完整：%s。查询已失败关闭；"
                         "如需恢复，请运行 `wsidx build --force`。" % ", ".join(missing))
    try:
        meta = json.loads(read_text(os.path.join(active, "meta.json")) or "{}")
    except Exception as exc:
        raise ValueError("当前代际 meta.json 无法解析：%s。查询已失败关闭；"
                         "如需恢复，请运行 `wsidx build --force`。" % exc)
    meta_generation = meta.get("generation") if isinstance(meta, dict) else None
    if type(meta_generation) is not int or meta_generation != generation:
        raise ValueError("CURRENT.json 的 generation 与代际 meta.json 不一致。"
                         "查询已失败关闭；如需恢复，请运行 `wsidx build --force`。")
    return active


def generation_id_at(index_path):
    if is_sqlite_index(index_path):
        return index_path.revision
    path = Path(index_path)
    if path.parent.name == GENERATION_DIRNAME and _GENERATION_ID.fullmatch(path.name):
        return path.name
    return None


def read_generation(root, generation_id):
    """Read an explicitly selected, retained generation without following CURRENT.json."""
    match = _GENERATION_ID.fullmatch(generation_id)
    if not match:
        raise ValueError(f"无效的索引代际 ID：{generation_id!r}")
    index = Path(index_base_dir(root)) / GENERATION_DIRNAME / generation_id
    if not index.is_dir():
        if sqlite_database_at(root) is not None:
            current = current_index_dir(root)
            if is_sqlite_index(current) and current.revision == generation_id:
                return current, current.meta
        raise FileNotFoundError(f"索引代际 {generation_id} 已不可用，请重新运行 panel ask")
    if index.resolve() != index:
        raise ValueError("索引代际目录含重解析路径")
    for name in GENERATED_ARTIFACTS:
        artifact = index / name
        if not artifact.is_file() or artifact.resolve() != artifact:
            raise ValueError(f"索引代际产物无效：{name}")
    with (index / "meta.json").open(encoding="utf-8-sig") as stream:
        meta = json.load(stream)
    number = meta.get("generation") if isinstance(meta, dict) else None
    if type(number) is not int or match[1] != str(number):
        raise ValueError("索引代际 ID 与 meta.json 不一致")
    return index, meta


def next_generation_number(root):
    """Choose the next generation from complete immutable directories.

    This deliberately does not require CURRENT.json to be readable, so
    `build --force` remains a recovery path for a broken pointer.
    """
    base = index_base_dir(root)
    generations = os.path.join(base, GENERATION_DIRNAME)
    known = []
    pointer = os.path.join(base, CURRENT_GENERATION_FILE)
    if os.path.isfile(pointer):
        try:
            pointer_data = json.loads(read_text(pointer) or "{}")
            if pointer_data.get("schema") == SQLITE_POINTER_SCHEMA:
                with index_read_scope():
                    pointer_generation = _open_database(base, pointer_data).meta["generation"]
                return pointer_generation + 1
            pointer_generation = int(pointer_data.get("generation"))
            if pointer_generation >= 0:
                known.append(pointer_generation)
        except IndexBusyError:
            raise
        except Exception:
            pass
    if os.path.isdir(generations):
        for name in os.listdir(generations):
            match = _GENERATION_ID.fullmatch(name)
            if not match:
                continue
            path = os.path.join(generations, name)
            if not os.path.isdir(path):
                continue
            generation_number = int(match.group(1))
            # Even an incomplete final directory reserves its sequence number.
            known.append(generation_number)
    if known:
        return max(known) + 1

    # Legacy flat indexes predate immutable generations.
    legacy_meta = os.path.join(base, "meta.json")
    if os.path.isfile(legacy_meta):
        try:
            old = json.loads(read_text(legacy_meta) or "{}") or {}
            return int(old.get("generation", 0)) + 1
        except Exception:
            pass
    return 1


def _sync_file(path):
    with io.open(path, "r+b") as stream:
        stream.flush()
        os.fsync(stream.fileno())


def _write_edges(path, edges):
    """Write sorted edge records and derive the offsets from the bytes written."""
    ranges = {}
    offset = 0
    with io.open(path, "wb") as stream:
        for edge in edges:
            raw = (json.dumps(edge, ensure_ascii=False) + "\n").encode("utf-8")
            end = offset + len(raw)
            stream.write(raw)
            target = edge["to"]
            bounds = ranges.get(target)
            if bounds is None:
                ranges[target] = [offset, end]
            else:
                bounds[1] = end
            offset = end
    return {"schema": OFFSET_SCHEMA, "bytes": offset, "lines": len(edges), "ranges": ranges}


def _switch_pointer(base, pointer, nonce):
    temporary = os.path.join(base, ".%s.%s.tmp" % (CURRENT_GENERATION_FILE, nonce))
    try:
        with io.open(temporary, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(pointer, ensure_ascii=False) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        retry_permission(os.replace, temporary, os.path.join(base, CURRENT_GENERATION_FILE), timeout=1.0)
    finally:
        if os.path.exists(temporary):
            os.remove(temporary)


def publish_build_generation(root, manifest, edges, externals, meta, *, sidecar=None):
    """Write a complete immutable generation, then atomically switch CURRENT.json."""
    base = index_base_dir(root)
    generations = os.path.join(base, GENERATION_DIRNAME)
    os.makedirs(generations, exist_ok=True)
    nonce = uuid.uuid4().hex[:12]
    staging = os.path.join(generations, ".staging-%d-%s" % (os.getpid(), nonce))
    os.mkdir(staging)
    try:
        with io.open(os.path.join(staging, "manifest.jsonl"), "w", encoding="utf-8", newline="\n") as stream:
            for record in manifest:
                stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        edge_index = _write_edges(os.path.join(staging, EDGE_FILE), edges)
        with io.open(os.path.join(staging, OFFSET_FILE), "w", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(edge_index, ensure_ascii=False) + "\n")
        with io.open(os.path.join(staging, "external.jsonl"), "w", encoding="utf-8", newline="\n") as stream:
            for anchor in externals:
                stream.write(json.dumps(anchor, ensure_ascii=False) + "\n")
        with io.open(os.path.join(staging, "meta.json"), "w", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
        files = GENERATED_ARTIFACTS
        if sidecar is not None:
            filename, data = sidecar
            with io.open(os.path.join(staging, filename), "wb") as stream:
                stream.write(data)
            files += (filename,)
        for name in files:
            _sync_file(os.path.join(staging, name))

        generation_id = "g%d-%s" % (int(meta["generation"]), nonce)
        published = os.path.join(generations, generation_id)
        os.replace(staging, published)
        _switch_pointer(base, {"schema": CURRENT_POINTER_SCHEMA, "generation": int(meta["generation"]),
                               "generation_id": generation_id}, nonce)
    except Exception:
        if os.path.isdir(staging):
            shutil.rmtree(staging, ignore_errors=True)
        raise

    # Keep the historical flat artifact paths readable for older consumers.
    # Internal readers use CURRENT.json and never combine these compatibility copies.
    mirror_errors = []
    for name in GENERATED_ARTIFACTS:
        src = os.path.join(published, name)
        tmp = os.path.join(base, ".%s.%s.tmp" % (name, nonce))
        try:
            shutil.copyfile(src, tmp)
            os.replace(tmp, os.path.join(base, name))
        except OSError as exc:
            mirror_errors.append({"artifact": name, "error": str(exc)})
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
    return published, mirror_errors


def publish_sqlite_generation(root, database, files, edges, externals, meta, *, facts=None,
                              delta=None, maintenance=None):
    from wsidx_core.sqlite_store import publish

    if database is not None:
        revision, changes = publish(database, files, edges, externals, meta, facts=facts,
                                    delta=delta, maintenance=maintenance)
        return database, revision, changes
    base = Path(index_base_dir(root))
    if base.resolve() != base:
        raise ValueError("SQLite 索引目录含重解析路径")
    nonce = uuid.uuid4().hex[:12]
    database = base / f"index-{nonce}.sqlite3"
    with tempfile.TemporaryDirectory(prefix=".sqlite-setup-", dir=base) as directory:
        temporary = Path(directory).resolve()
        if temporary.parent != base:
            raise ValueError("SQLite 临时目录超出索引范围")
        staging = temporary / database.name
        revision, changes = publish(staging, files, edges, externals, meta, new=True, facts=facts)
        os.replace(staging, database)
    try:
        _switch_pointer(base, {"schema": SQLITE_POINTER_SCHEMA, "database": database.name}, nonce)
    except Exception:
        database.unlink(missing_ok=True)
        raise
    return database, revision, changes


def has_manifest(index_path):
    return is_sqlite_index(index_path) or os.path.isfile(os.path.join(index_path, "manifest.jsonl"))


def read_metadata(index_path, *, required=False):
    if is_sqlite_index(index_path):
        return index_path.meta.copy()
    path = os.path.join(index_path, "meta.json")
    if required:
        with io.open(path, encoding="utf-8-sig") as stream:
            return json.load(stream)
    if os.path.isfile(path):
        return json.loads(read_text(path) or "{}")
    return {}


def read_manifest(index_path):
    """Read the manifest from an already selected generation."""
    if is_sqlite_index(index_path):
        return index_path.manifest()
    with io.open(os.path.join(index_path, "manifest.jsonl"), encoding="utf-8-sig") as stream:
        return [json.loads(line) for raw in stream if (line := raw.strip())]


def scan_manifest(index_path):
    if is_sqlite_index(index_path):
        yield from index_path.manifest()
        return
    with io.open(os.path.join(index_path, "manifest.jsonl"), encoding="utf-8-sig") as stream:
        for raw in stream:
            if raw.strip():
                yield json.loads(raw)


def scan_anchors(index_path, *, required=False):
    if is_sqlite_index(index_path):
        yield from index_path.anchors()
        return
    path = os.path.join(index_path, "external.jsonl")
    if required or os.path.isfile(path):
        with io.open(path, encoding="utf-8-sig") as stream:
            for raw in stream:
                if raw.strip():
                    yield json.loads(raw)


def has_dependencies(index_path, filename):
    if is_sqlite_index(index_path):
        return index_path.tracked
    return os.path.isfile(os.path.join(index_path, filename))


def read_dependencies(index_path, filename):
    if is_sqlite_index(index_path):
        return index_path.dependencies()
    return (Path(index_path) / filename).read_bytes()


def load_prev_generation(root):
    """Select the previous generation and load its metadata before any large artifacts."""
    try:
        path = current_index_dir(root)
        if is_sqlite_index(path):
            return path, path.meta
        if not all(os.path.isfile(os.path.join(path, name)) for name in ("manifest.jsonl", EDGE_FILE)):
            return None
        with io.open(os.path.join(path, "meta.json"), encoding="utf-8-sig") as stream:
            meta = json.load(stream)
    except (OSError, ValueError, RecursionError):
        return None
    return (path, meta) if isinstance(meta, dict) else None


def _records_by_source(rows):
    groups = {}
    for record in rows:
        groups.setdefault(record["from"], []).append(record)
    return groups


def load_prev_relations(index_path):
    """Group reusable relations by source within the already pinned generation."""
    try:
        if is_sqlite_index(index_path):
            return _records_by_source(index_path.edges()), _records_by_source(index_path.anchors())
        with io.open(os.path.join(index_path, EDGE_FILE), encoding="utf-8-sig") as stream:
            by_from = _records_by_source(json.loads(line) for line in stream if line.strip())
        ext_by_from = _records_by_source(scan_anchors(index_path))
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return None
    return by_from, ext_by_from


__all__ = (
    "index_base_dir", "current_index_dir", "next_generation_number", "_sync_file",
    "generation_id_at", "read_generation",
    "publish_build_generation", "read_manifest", "load_prev_generation", "load_prev_relations",
)
