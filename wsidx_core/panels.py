"""Local child panel declarations and ownership boundaries."""

import errno
import json
import os
import re
import stat
import tempfile
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath

from wsidx_core.contracts import INDEX_DIRNAME
from wsidx_core.filesystem_paths import long_path, workspace_path
from wsidx_core.lookup import norm
from wsidx_core.workspace_scan import SKIP_DIRS, is_directory_link


REGISTRY_NAME = "panels.json"


class PanelConfigError(ValueError):
    pass


class PanelBusyError(OSError):
    pass


def relative_path(value):
    if not isinstance(value, str):
        raise PanelConfigError("路径必须为字符串")
    parts = value.replace("\\", "/").split("/")
    if any(not part or part in (".", "..") or part.endswith((".", " "))
           or re.search(r'[<>:"|?*\x00-\x1f]', part) for part in parts):
        raise PanelConfigError(f"需要面板内的相对路径：{value!r}")
    return "/".join(parts)


def query_path(value):
    """Accept leading current-directory components on user-supplied paths."""
    return relative_path(norm(value))


def is_basename_query(value):
    """Classify the original spelling before removing a directory prefix."""
    return not any(separator in value for separator in "/\\:")


def panel_id(value):
    if value == ".":
        return value
    if not isinstance(value, str) or any(
            not re.fullmatch(r"[\w-]+", part) for part in value.split("/")):
        raise PanelConfigError(f"面板名由字母、数字、下划线或连字符组成，层级用 /：{value!r}")
    return value


def within(relative, directory):
    relative, directory = os.path.normcase(relative), os.path.normcase(directory)
    return relative == directory or relative.startswith(directory + os.sep)


@dataclass(frozen=True)
class Mount:
    name: str
    directory: str
    topics: tuple
    depends_on: tuple


def _strings(value):
    if not isinstance(value, (tuple, list)) or not all(
            isinstance(s, str) and s.strip() for s in value):
        raise PanelConfigError("主题和依赖必须是非空字符串列表")
    return tuple(dict.fromkeys(s.strip() for s in value))


def _validated_mounts(rows):
    if not isinstance(rows, list):
        raise PanelConfigError("children 必须为列表")
    mounts = []
    names = set()
    directories = set()
    reserved = {name.casefold() for name in SKIP_DIRS}
    for row in rows:
        if not isinstance(row, dict):
            raise PanelConfigError("子面板条目必须为对象")
        name = panel_id(row.get("name"))
        name_key = name.casefold()
        if name == "." or "/" in name or name_key in names:
            raise PanelConfigError(f"重复或无效的子面板名：{name}")
        names.add(name_key)
        directory = relative_path(row.get("directory"))
        key = os.path.normcase(directory).replace(os.sep, "/")
        if key in directories or any(part.casefold() in reserved for part in key.split("/")):
            raise PanelConfigError(f"重复或保留的子面板目录：{directory}")
        directories.add(key)
        topics = _strings(row.get("topics", ()))
        depends_on = tuple(panel_id(item) for item in _strings(row.get("depends_on", ())))
        mounts.append(Mount(name, directory, topics, depends_on))
    for directory in directories:
        if any(str(parent) in directories for parent in PurePosixPath(directory).parents):
            raise PanelConfigError(f"子面板目录重叠，请在上级面板内登记下一级：{directory}")
    return tuple(sorted(mounts, key=lambda item: item.name.casefold()))


def _registry_path(root):
    return Path(workspace_path(root)) / INDEX_DIRNAME / REGISTRY_NAME


def read_mounts(root):
    path = _registry_path(root)
    try:
        if path.is_symlink():
            raise PanelConfigError(f"子面板登记表为符号链接：{path}")
        with path.open(encoding="utf-8-sig") as handle:
            data = json.load(handle)
        if is_directory_link(path.parent):
            raise PanelConfigError(f"索引目录为目录链接：{path.parent}")
        if not isinstance(data, dict) or data.get("schema") != 1:
            raise PanelConfigError("不支持的子面板登记表版本")
        return _validated_mounts(data.get("children"))
    except FileNotFoundError:
        return ()
    except (ValueError, OSError) as exc:
        raise PanelConfigError(f"无法读取子面板登记表 {path}：{exc}") from exc


def panel_boundaries(root):
    return sorted(mount.directory for mount in read_mounts(root))


def registered_workspace_path(root):
    """Walk explicit parent mounts and recover this panel's path from the top."""
    directory = Path(workspace_path(root))
    owner = directory
    for parent in directory.parents:
        if not _registry_path(parent).is_file():
            continue
        try:
            mounts = read_mounts(parent)
        except PanelConfigError:
            # An unrelated enclosing workspace cannot establish ownership.
            continue
        if any(parent / mount.directory == owner for mount in mounts):
            owner = parent
    return directory.relative_to(owner).as_posix() if owner != directory else None


def indexed_boundaries(meta):
    return (meta.get("analysis_profile") or {}).get("panel_boundaries", [])


def child_directory(root, directory):
    result = root
    for part in directory.split("/"):
        result = result / part
        path = long_path(result)
        if is_directory_link(path):
            raise PanelConfigError(f"子面板目录含有目录链接：{result}")
        if not stat.S_ISDIR(os.stat(path).st_mode):
            raise NotADirectoryError(str(result))
    return result


@contextmanager
def panel_lock(root, *, filename="panels.lock"):
    """Serialize registration changes and maintenance within one panel."""
    directory = _registry_path(root).parent
    if is_directory_link(directory):
        raise PanelConfigError(f"索引目录为目录链接：{directory}")
    directory.mkdir(exist_ok=True)
    with (directory / filename).open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            raise PanelBusyError(f"该面板正在更新：{root}") from exc
        # Closing the handle also releases the OS lock after an interrupted run.
        yield


def update_mount(root, name, directory=None, topics=(), depends_on=()):
    """Replace one local declaration. Removing it leaves the workspace intact."""
    with panel_lock(root):
        mounts = {mount.name.casefold(): asdict(mount) for mount in read_mounts(root)}
        key = name.casefold()
        if directory is None:
            if key not in mounts:
                raise PanelConfigError(f"未登记的子面板：{name}")
            del mounts[key]
        else:
            directory = relative_path(directory)
            child_directory(root, directory)
            mounts[key] = asdict(Mount(name, directory, topics, depends_on))
        children = _validated_mounts(list(mounts.values()))
        path = _registry_path(root)
        temp = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n",
                                             dir=path.parent, delete=False) as handle:
                temp = Path(handle.name)
                json.dump({"schema": 1, "children": [asdict(m) for m in children]},
                          handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, path)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)
