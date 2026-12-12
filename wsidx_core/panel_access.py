"""Traverse panel declarations and resolve their published index scope."""

from dataclasses import dataclass
from pathlib import Path

from wsidx_core.filesystem_paths import display_path, long_path
from wsidx_core.freshness import baseline_integrity
from wsidx_core.generation_store import current_index_dir, has_manifest, read_generation, read_metadata
from wsidx_core.panels import (
    PanelConfigError, child_directory, indexed_boundaries, panel_id, read_mounts, registered_workspace_path, within,
)


INDEX_ERRORS = (OSError, ValueError, AttributeError, KeyError, TypeError)


@dataclass(frozen=True)
class Panel:
    id: str
    path: str
    parent: str | None = None
    topics: tuple = ()
    depends_on: tuple = ()


class PanelRequestError(ValueError):
    pass


class PanelTree:
    def __init__(self, root):
        self.root = root
        self.top = Panel(".", ".")
        self.mounts = {}
        self.errors = {}

    def directory(self, panel):
        return self.root if panel == self.top else self.root / panel.path

    def children(self, panel):
        if panel.id not in self.mounts:
            try:
                if panel != self.top:
                    child_directory(self.root, panel.path)
                self.mounts[panel.id] = read_mounts(self.directory(panel))
            except (FileNotFoundError, NotADirectoryError) as exc:
                self.errors[panel.id] = ("missing-directory", str(exc))
            except (PanelConfigError, OSError) as exc:
                self.errors[panel.id] = ("unreadable-registry", str(exc))
            self.mounts.setdefault(panel.id, ())
        for mount in self.mounts[panel.id]:
            name = mount.name if panel == self.top else f"{panel.id}/{mount.name}"
            path = mount.directory if panel == self.top else f"{panel.path}/{mount.directory}"
            yield mount.directory, Panel(name, path, panel.id, mount.topics, mount.depends_on)

    def _children(self, panel):
        children = list(self.children(panel))
        if panel.id in self.errors:
            state, message = self.errors[panel.id]
            if state == "missing-directory":
                raise PanelRequestError(f"{panel.id} 的目录不可用：{message}")
            raise PanelConfigError(message)
        return children

    def resolve(self, value):
        name = panel_id(value)
        panel = self.top
        if name != ".":
            for part in name.split("/"):
                match = next((child for _, child in self._children(panel)
                              if child.id.rsplit("/", 1)[-1].casefold() == part.casefold()), None)
                if match is None:
                    raise PanelRequestError(f"未登记的面板：{name}")
                panel = match
        return panel

    def owner(self, path):
        panel = self.top
        while True:
            match = next(((mount, child) for mount, child in self._children(panel)
                          if within(path, mount)), None)
            if match is None:
                return panel, path
            mount, panel = match
            path = path[len(mount):].lstrip("/")
            if not path:
                raise PanelRequestError(f"请指定面板 {panel.id} 内的文件路径")

    def walk(self):
        pending = [self.top]
        while pending:
            panel = pending.pop()
            yield panel
            pending.extend(child for _, child in reversed(list(self.children(panel))))


def owner_hint(root, path, *, command, task=None, cases=False, case_value=None, graph_only=False, limit=None, depth=2,
               prefix=(), reference_flags=()):
    """Route only an unresolved relative path. Never run or replay validation."""
    from wsidx_core.check_arguments import brief_command, check_flags
    from wsidx_core.panels import query_path

    try:
        tree = PanelTree(Path(root))
        name, separator, suffix = path.partition(":")
        if separator:
            panel, leaf = tree.resolve(name), query_path(suffix)
        else:
            panel, leaf = tree.owner(query_path(path))
    except (PanelConfigError, PanelRequestError, OSError):
        return {}
    if panel == tree.top or leaf == "-":
        return {}
    target = f"{panel.id}:{leaf}"
    message = f"当前面板未收录此路径。按登记目录可改查 {target}，尚未核实该面板的索引。"
    options = dict(task=task, cases=cases, case_value=case_value, graph_only=graph_only, limit=limit)
    if reference_flags or depth != 2 or (limit is not None and limit <= 0):
        # panel ask cannot express these filters. Keep the same operation on
        # the owner index, pin the path and never forward execution options.
        try:
            owner = child_directory(tree.root, panel.path)
        except (PanelConfigError, OSError):
            return {}
        disabled = [arg for arg in prefix if arg.startswith("--disable-module=")]
        argv = ["--root", display_path(owner), *disabled, command]
        if command == "check":
            argv.extend(["--brief", f"--depth={depth}"])
        # ./ pins the exact spelling and protects option-like names. A bare
        # -- would turn any filters appended by the caller into target paths.
        argv.extend([*reference_flags, *check_flags(**options), "./" + leaf])
        message += "为保留查询条件，建议直接查该子面板的索引，范围限该面板。"
    else:
        argv = brief_command(command, target, prefix=prefix, **options)
    return {"panel_hint": {"target": target, "message": message, "command": argv}}


def panel_snapshot(root, boundaries, generation=None, *, mount_path=None, require_relations=True):
    if generation is None:
        index = current_index_dir(root)
        if not has_manifest(index):
            return index, {}, "unbuilt"
        meta = read_metadata(index, required=True)
        if not isinstance(meta, dict):
            raise ValueError(f"无效的索引元数据：{index}")
    else:
        index, meta = read_generation(root, generation)
    state = scope_state(root, meta, boundaries, mount_path=mount_path,
                        check_imports=generation is None and require_relations)
    return index, meta, state


def scope_state(root, meta, boundaries, *, mount_path=None, check_imports=True):
    """Check the metadata of the selected read view without reopening CURRENT."""
    if indexed_boundaries(meta) != boundaries:
        return "scope-outdated"
    if check_imports:
        profile = meta.get("analysis_profile") or {}
        python = profile.get("modules", {}).get("python-imports", {})
        if python.get("state") == "available":
            try:
                from wsidx_core.python_imports import namespace_prefix, package_profile
            except ModuleNotFoundError:
                pass  # The optional analyzer is absent from this installation.
            else:
                saved = profile.get("python_namespace_package")
                regular = profile.get("python_root_package")
                if (python.get("revision", 0) < 5 or mount_path is None
                        or namespace_prefix(mount_path, regular) != saved):
                    # A subtree may also be queried as a standalone panel tree.
                    # Check its actual owner before declaring the generation stale.
                    expected = package_profile(long_path(root), registered_workspace_path(root))
                    if regular != expected.get("python_root_package") or saved != expected.get("python_namespace_package"):
                        return "scope-outdated"
    return "ready"


def ready_panel(tree, panel, generation=None, *, require_relations=True):
    boundaries = sorted(mount for mount, _ in tree.children(panel))
    status = {"panel": panel.id, "path": panel.path, "panel_boundaries": boundaries}
    if panel.id in tree.errors:
        status["state"], status["message"] = tree.errors[panel.id]
        return status, None
    try:
        index, meta, state = panel_snapshot(tree.directory(panel), boundaries, generation,
                                            mount_path=panel.path, require_relations=require_relations)
        integrity = baseline_integrity(meta)
    except FileNotFoundError as exc:
        state = "generation-unavailable" if generation is not None else "unreadable-index"
        return dict(status, state=state, message=str(exc)), None
    except INDEX_ERRORS as exc:
        return dict(status, state="unreadable-index", message=str(exc)), None
    status.update(state=state, generation=meta.get("generation"), built_at=meta.get("built_at"),
                  baseline_integrity=integrity)
    if generation is not None and state == "scope-outdated":
        # Maintenance cannot repair a retained generation. Consult CURRENT only
        # to choose a recovery step, never to substitute its evidence.
        try:
            _, _, current = panel_snapshot(tree.directory(panel), boundaries,
                                           mount_path=panel.path, require_relations=require_relations)
        except INDEX_ERRORS:
            status["message"] = "指定代际范围已过期，无法核实当前索引。请先用 panel list 检查状态。"
            return status, None
        if current == "ready":
            status["message"] = "指定代际范围已过期，当前索引范围已更新。请重新运行 panel ask 获取新代际并核对条目编号。"
            return status, None
        status["message"] = "当前索引范围尚未更新。请先维护，再重新运行 panel ask 获取新代际。"
    if state in ("unbuilt", "scope-outdated"):
        status["hint"] = ["--root", display_path(tree.directory(panel)), "panel", "maintain"]
    return status, (index, meta) if state == "ready" else None


def assert_owned(root, relative, boundaries):
    if relative == "-":
        raise PanelRequestError("请直接指定文件路径")
    root = Path(long_path(root))
    try:
        resolved = (root / relative).resolve().relative_to(root).as_posix()
    except (OSError, ValueError, RuntimeError) as exc:
        raise PanelRequestError(f"文件路径超出面板范围：{relative}") from exc
    if any(within(relative, mount) or within(resolved, mount) for mount in boundaries):
        raise PanelRequestError(f"文件由下一级面板维护：{relative}")
    return resolved
