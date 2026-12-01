"""Bounded source observations for a reported set of project paths."""

import hashlib
import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from wsidx_core.atomic_file import retry_permission
from wsidx_core.content_profile import BINARY_EXT, HEAD_CAP_MB, add_plain_summary, manifest_record
from wsidx_core.content_readers import CONTENT_CAP, CONTENT_MODULES
from wsidx_core.file_fingerprint import file_record_state
from wsidx_core.filesystem_paths import long_path
from wsidx_core.text_reader import decode_text, read_at_most
from wsidx_core.workspace_scan import is_directory_link


class ReconcileRequired(ValueError):
    """The reported paths cannot establish a local update safely."""


class SourceChanging(OSError):
    """A source changed while it was being observed."""


def _identity(info):
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _same_open_file(path_info, handle_info):
    # Windows may provide different ctime values through stat and fstat.
    # Older runtimes may also omit the handle's inode and device identifiers.
    a, b = _identity(path_info), _identity(handle_info)
    # Windows derives executable permission from the suffix for lstat(), but
    # an open file descriptor may only carry the file type and generic mode.
    mode = stat.S_IFMT if os.name == "nt" else int
    return mode(a[2]) == mode(b[2]) and a[3:5] == b[3:5] and (
        not a[1] or not b[1] or a[:2] == b[:2])


@dataclass
class Observation:
    record: dict
    raw: bytes | None


class ProjectSources:
    def __init__(self, root, cap):
        self.root = Path(long_path(root))
        self.cap = cap
        self.opened = []
        self.checked = set()

    def locate(self, relative, *, allow_directory=False):
        path = self.root / relative
        self.checked.add(relative)
        # Check named ancestors before following the path into the project.
        for parent in reversed(path.parents):
            if parent != self.root and parent.is_relative_to(self.root) and is_directory_link(parent):
                raise ReconcileRequired(f"目录状态变化，需要重新核验范围：{relative}")
        try:
            info = path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            return relative, None, None
        regular = stat.S_ISREG(info.st_mode)
        directory = allow_directory and stat.S_ISDIR(info.st_mode)
        if not (regular or directory) or is_directory_link(path):
            raise ReconcileRequired(f"路径类型变化，需要重新核验范围：{relative}")
        try:
            canonical = path.resolve(strict=True).relative_to(self.root).as_posix()
        except FileNotFoundError as exc:
            raise SourceChanging(f"核对时路径已移走：{relative}") from exc
        except ValueError as exc:
            raise ReconcileRequired(f"路径已指向项目范围之外：{relative}") from exc
        return canonical, path, info

    def observe(self, relative, path, info, purpose):
        record = manifest_record(relative, info)
        ext = record["ext"]
        summary = (info.st_size <= HEAD_CAP_MB * 1024 * 1024
                   and ext not in BINARY_EXT and ext not in CONTENT_MODULES)
        fingerprint = info.st_size <= self.cap
        raw = None
        if summary or fingerprint:
            try:
                handle = retry_permission(path.open, "rb")
            except FileNotFoundError as exc:
                raise SourceChanging(f"打开前文件已移走：{relative}") from exc
            with handle:
                measurement = {"path": relative, "purpose": purpose, "bytes": 0}
                self.opened.append(measurement)
                opened = os.fstat(handle.fileno())
                if not _same_open_file(info, opened):
                    raise SourceChanging(f"读取前文件已变化：{relative}")
                raw = handle.read(info.st_size + 1)
                measurement["bytes"] = len(raw)
                if len(raw) != info.st_size or _identity(os.fstat(handle.fileno())) != _identity(opened):
                    raise SourceChanging(f"读取期间文件已变化：{relative}")
            try:
                latest = path.lstat()
            except FileNotFoundError as exc:
                raise SourceChanging(f"读取后文件已移走：{relative}") from exc
            if _identity(latest) != _identity(info):
                raise SourceChanging(f"读取后文件已变化：{relative}")
        if fingerprint:
            record["fingerprint"] = hashlib.sha1(raw).hexdigest()[:16]
        if summary:
            add_plain_summary(record, decode_text(raw))
        return Observation(record, raw)

    def verify(self, relative, record, purpose):
        canonical, path, info = self.locate(relative)
        if path is None or canonical != relative:
            raise ReconcileRequired(f"发现未申报的路径变化：{relative}")
        observation = self.observe(relative, path, info, purpose)
        keys = ("size", "mtime_ns", "fingerprint")
        if any(record.get(key) != observation.record.get(key) for key in keys):
            raise ReconcileRequired(f"发现未申报的内容或元数据变化：{relative}")
        return observation


def live_check(root, path, record, *, collect_contract=None):
    root = Path(long_path(root))
    file = root / path
    try:
        if not file.resolve(strict=True).is_relative_to(root):
            return {"state": "invalid-path"}
    except FileNotFoundError:
        return {"state": "missing"}
    except (OSError, RuntimeError):
        return {"state": "unreadable"}
    if not file.is_file():
        return {"state": "invalid-path"}
    indexed_state = file_record_state(file, record) if record else "unindexed"
    extension = file.suffix.lower()
    if extension not in (".py", ".pyw", ".json"):
        return {"state": "unavailable", "index_state": indexed_state}
    try:
        with file.open("rb") as handle:
            data = read_at_most(handle, CONTENT_CAP + 1, record.get("size") if record else None)
        if len(data) > CONTENT_CAP:
            return {"state": "over-limit", "index_state": indexed_state}
        if extension == ".json":
            json.loads(data)
        else:
            compile(data, path, "exec", dont_inherit=True)
            if collect_contract is not None:
                collect_contract(data)
    except (SyntaxError, ValueError, RecursionError) as exc:
        return {"state": "syntax-error", "index_state": indexed_state,
                "line": getattr(exc, "lineno", None),
                "message": getattr(exc, "msg", str(exc))[:300]}
    except OSError:
        return {"state": "unreadable", "index_state": indexed_state}
    return {"state": "syntax-ok", "index_state": indexed_state}
