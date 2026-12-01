"""Select scoped project maintenance and drive it with explicit paths or notifications."""

import math
import os
from contextlib import closing
from pathlib import Path
import sys
from time import monotonic, sleep
from types import SimpleNamespace

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from wsidx_core.content_readers import AnalysisModules
from wsidx_core.contracts import IGNORE_FILE, INDEX_DIRNAME, IndexBusyError
from wsidx_core.execution import DEFAULT_EXECUTION, add_execution_options, execution_for
from wsidx_core.file_fingerprint import DEFAULT_CONTENT_CAP_MB
from wsidx_core.filesystem_paths import display_path, long_path
from wsidx_core.freshness import baseline_integrity, project_baseline_usable
from wsidx_core.generation_store import (
    current_index_dir, generation_id_at, has_dependencies, index_read_scope, is_sqlite_index,
)
from wsidx_core.panels import PanelBusyError, PanelConfigError, panel_boundaries, panel_lock, relative_path
from wsidx_core.project_background import (
    START_LOCK, BackgroundReport, launch, read_project_json, read_status, write_project_json,
)
from wsidx_core.project_index import SIDECAR, in_scope, rebuild_project, update_project
from wsidx_core.project_sources import ReconcileRequired, SourceChanging
from wsidx_core.report import emit
from wsidx_core.workspace_scan import load_ignore


SETTINGS = "project-update.json"
WATCH_LOCK = "project-watch.lock"
MODES = ("manual", "realtime")
CACHE_MODES = ("off", "light")
QUIET_SECONDS = 0.2
MAX_BATCH_DELAY = 1.25
IDLE_WAIT = 0.5
COMMAND_SCHEMA = {"name": "project", "args": ["enable | mode | status | update | watch | start | disable"],
                  "does": "开启项目级按路径维护、查看读取与引用核验，或监听 Windows 目录变化。"}
WORKFLOW = {
    "enable": ["project", "enable", "--mode", "manual"],
    "sqlite": ["project", "enable", "--storage", "sqlite"],
    "update_paths": ["project", "update", "<changed file>", "<another changed file>"],
    "reconcile": ["project", "update", "--reconcile"],
    "automatic": ["project", "start", "--cache", "off"],
    "foreground": ["project", "watch"],
    "manual": ["project", "mode", "manual"],
    "impact_scope": "Python 可静态定位的本地调用参数检查。其它已知引用可返回待复核项。",
    "update_scope": "按报告路径更新相关索引关系。JSONL 发布完整快照，SQLite 提交变动记录。",
}


def add_project_parser(subcommands):
    command = subcommands.add_parser("project", help="项目级手动与实时更新")
    actions = command.add_subparsers(dest="project_action", required=True)
    enable = actions.add_parser("enable", help="初始化项目维护基线")
    enable.add_argument("--mode", choices=MODES, default="manual")
    enable.add_argument("--storage", choices=("sqlite", "jsonl"),
                        help="选择存储格式并重建基线。省略时沿用当前格式，首次默认 JSONL")
    enable.add_argument("--content-cap-mb", type=float, default=DEFAULT_CONTENT_CAP_MB)
    add_execution_options(enable)
    mode = actions.add_parser("mode", help="切换已启用项目的模式")
    mode.add_argument("mode", choices=MODES)
    actions.add_parser("status", help="显示项目模式、代际和监听状态")
    update = actions.add_parser("update", help="更新已知路径及受影响关系")
    update.add_argument("paths", nargs="*")
    update.add_argument("--reconcile", action="store_true", help="重新枚举项目并建立完整基线")
    add_execution_options(update)
    actions.add_parser("watch", help="选择实时模式并在当前进程中监听")
    start = actions.add_parser("start", help="在 Windows 后台启动当前项目的低优先级监听")
    start.add_argument("--cache", choices=CACHE_MODES, help="附加内存缓存，默认 off；light 缓存小型维护记录")
    actions.add_parser("disable", help="关闭该项目的专用维护模式")


def _settings_path(root):
    return root / INDEX_DIRNAME / SETTINGS


def _settings(root, *, required=False):
    path = _settings_path(root)
    try:
        data = read_project_json(path)
    except FileNotFoundError:
        if required:
            raise ValueError("请先运行 project enable 建立维护基线")
        return None
    if (not isinstance(data, dict) or data.get("schema") != 1 or data.get("mode") not in MODES
            or type(data.get("content_cap_mb")) not in (int, float)
            or not math.isfinite(data["content_cap_mb"]) or data["content_cap_mb"] <= 0
            or not isinstance(data.get("disabled_modules"), list)
            or not all(isinstance(item, str) for item in data["disabled_modules"])
            or data.get("cache", "off") not in CACHE_MODES):
        raise ValueError("项目维护配置无效")
    return data


def _save_settings(root, settings):
    write_project_json(_settings_path(root), settings, durable=True)


def _emit(root, action, state, **details):
    emit({"rec": "meta", "cmd": f"project {action}", "root": display_path(root), "state": state, **details})
    sys.stdout.flush()


def _check_mode(mode):
    if mode == "realtime" and os.name != "nt":
        raise ValueError("当前运行环境支持手动更新，实时目录通知需要 Windows")


def _environment(root, args, setting):
    return (setting["content_cap_mb"], AnalysisModules(setting["disabled_modules"]),
            panel_boundaries(root), execution_for(args, "maintain"))


def _baseline(root, args, setting, facts_cache=None, *, storage=None, maintenance=None):
    return rebuild_project(root, *_environment(root, args, setting), facts_cache=facts_cache,
                           storage=storage, maintenance=maintenance)


def _report_baseline(root, action, setting, result, reason, report=_emit, **details):
    meta, audit = result
    usable = project_baseline_usable(meta)
    report(root, action, "baseline-ready" if usable else "baseline-incomplete", mode=setting["mode"],
           reason=reason, scope="full-reconcile", files=meta["files"], baseline_integrity=baseline_integrity(meta),
           coverage=meta["coverage"], audit=audit, **details)
    return 0 if usable else 2


def _update(root, args, setting, paths, facts_cache=None, *, maintenance=None):
    cap, modules, boundaries, execution = _environment(root, args, setting)
    patterns = load_ignore(root)
    return update_project(root, paths, cap, modules, boundaries, patterns, execution,
                          facts_cache=facts_cache, maintenance=maintenance)


def _report_update(root, action, setting, result, report=_emit, **details):
    meta, audit = result
    if meta is not None:
        details["baseline_integrity"] = baseline_integrity(meta)
        details["content_scan_errors"] = meta["coverage"]["content_scan_errors"]["count"]
    report(root, action, "updated" if meta is not None else "unchanged", mode=setting["mode"],
           scope="reported-paths", audit=audit, **details)


def _watching(root):
    if not (root / INDEX_DIRNAME / WATCH_LOCK).is_file():
        return False
    try:
        with panel_lock(root, filename=WATCH_LOCK):
            return False
    except PanelBusyError:
        return True


def _status(root, setting):
    if setting is None:
        _emit(root, "status", "disabled", realtime_supported=os.name == "nt")
        return 0
    active = _watching(root)
    storage = {}
    try:
        with index_read_scope():
            index = current_index_dir(root)
            generation = generation_id_at(index)
            tracked = generation is not None and has_dependencies(index, SIDECAR)
            if is_sqlite_index(index):
                storage = {"storage": "sqlite", "database": f"{INDEX_DIRNAME}/{index.database.name}"}
    except (OSError, ValueError):
        generation, tracked = None, False
    _emit(root, "status", "enabled", mode=setting["mode"], watching=active,
          generation_id=generation, tracked_baseline=tracked, realtime_supported=os.name == "nt",
          cache_mode=setting.get("cache", "off"), last_background=read_status(root), **storage)
    return 0


def _watch_events(root, events, pending, patterns, boundaries):
    observed = False
    for path, action in events:
        relative = relative_path(path)
        normalized = relative.casefold()
        if normalized in (f"{INDEX_DIRNAME}/panels.json", IGNORE_FILE):
            return observed, "scope-configuration-changed"
        # Ignore this tool's own publications and files outside the panel's scope.
        if normalized.split("/")[0] == INDEX_DIRNAME or not in_scope(relative, patterns, boundaries):
            continue
        if action == 3 and os.path.isdir(long_path(root / relative)):
            continue
        pending.add(relative)
        observed = True
    return observed, None


def _watch(root, args, *, background=None):
    from wsidx_core.sqlite_maintenance import MaintenanceSession
    from wsidx_core.windows_watch import NotificationsLost, WindowsWatch

    _check_mode("realtime")
    _settings(root, required=True)
    pending = set()
    reason = None
    first_event = last_event = retry_at = 0.0
    report = background or _emit
    with panel_lock(root, filename=WATCH_LOCK), WindowsWatch(root) as stream, closing(MaintenanceSession()) as session:
        # The notifier is armed before the baseline to cover edits during startup.
        with panel_lock(root):
            setting = _settings(root, required=True)
            if setting["mode"] != "realtime":
                if background is not None:
                    report(root, "watch", "stopped")
                    return 0
                setting = setting | {"mode": "realtime"}
                _save_settings(root, setting)
            facts_cache = None
            if setting.get("cache", "off") == "light":
                from wsidx_core.project_cache import ProjectFactsCache

                facts_cache = ProjectFactsCache()
        maintenance = session if facts_cache is None else None

        def details(started):
            cache = facts_cache.status() if facts_cache is not None else {"mode": "off", "retained_bytes": 0}
            return {"cache": cache, "elapsed_ms": round((monotonic() - started) * 1000, 3)}

        started = monotonic()
        if background is not None:
            report(root, "watch", "starting", **details(started))
        while True:
            try:
                with panel_lock(root):
                    setting = _settings(root)
                    if setting is None or setting["mode"] != "realtime":
                        report(root, "watch", "stopped")
                        return 0
                    mounted = _baseline(root, args, setting, facts_cache, maintenance=maintenance)
                    if _report_baseline(root, "watch", setting, mounted, "watch-start", report, **details(started)):
                        return 2
                    patterns, boundaries = load_ignore(root), panel_boundaries(root)
                break
            except IndexBusyError:
                if background is not None:
                    report(root, "watch", "retrying")
                sleep(QUIET_SECONDS)
            except PanelBusyError:
                sleep(QUIET_SECONDS)
        if background is None:
            _emit(root, "watch", "watching", mode="realtime")
        while (setting := _settings(root)) is not None and setting["mode"] == "realtime":
            try:
                session.trim()
                delay = IDLE_WAIT
                if pending or reason:
                    deadline = (retry_at if reason else
                                max(retry_at, min(last_event + QUIET_SECONDS, first_event + MAX_BATCH_DELAY)))
                    delay = min(QUIET_SECONDS, max(0.0, deadline - monotonic()))
                events = stream.poll(delay)
                observed, changed_scope = _watch_events(root, events, pending, patterns, boundaries)
                reason = changed_scope or reason
                if observed:
                    last_event = monotonic()
                    first_event = first_event or last_event
            except NotificationsLost:
                reason = "notification-gap"
            now = monotonic()
            due = reason or (pending and (now - last_event >= QUIET_SECONDS or now - first_event >= MAX_BATCH_DELAY))
            if not due or now < retry_at:
                continue
            try:
                with panel_lock(root):
                    setting = _settings(root)
                    if setting is None or setting["mode"] != "realtime":
                        break
                    if reason is None:
                        try:
                            result = _update(root, args, setting, pending, facts_cache, maintenance=maintenance)
                            _report_update(root, "watch", setting, result, report, **details(now))
                        except ReconcileRequired as exc:
                            reason = str(exc)
                    if reason is not None:
                        mounted = _baseline(root, args, setting, facts_cache, maintenance=maintenance)
                        if _report_baseline(root, "watch", setting, mounted, reason, report, **details(now)):
                            return 2
                        patterns, boundaries = load_ignore(root), panel_boundaries(root)
                        reason = None
                    pending.clear()
                    first_event = last_event = retry_at = 0.0
            except IndexBusyError:
                if background is not None:
                    report(root, "watch", "retrying")
                retry_at = monotonic() + QUIET_SECONDS
            except (PanelBusyError, SourceChanging):
                # Keep the batch and process it after the next notification wait.
                retry_at = monotonic() + QUIET_SECONDS
        report(root, "watch", "stopped")
    return 0


def _start(root, args):
    _check_mode("realtime")
    with panel_lock(root, filename=START_LOCK):
        if _watching(root):
            setting = _settings(root)
            cache_mode = setting.get("cache", "off") if setting else "off"
            if args.cache is not None and args.cache != cache_mode:
                raise ValueError("后台已在运行；切换为手动并等监听停止后可选择缓存档位")
            _emit(root, "start", "already-watching", cache_mode=cache_mode)
            return 0
        with panel_lock(root):
            setting = _settings(root)
            if setting is None:
                setting = {"schema": 1, "content_cap_mb": DEFAULT_CONTENT_CAP_MB,
                           "disabled_modules": args.disable_module}
            cache_mode = args.cache or setting.get("cache", "off")
            _save_settings(root, setting | {"mode": "realtime", "cache": cache_mode})
        status = launch(root)
    _emit(root, "start", "started", mode="realtime", cache_mode=cache_mode, pid=status["pid"],
          watcher_state=status["state"])
    return 0


def cmd_project(args):
    action = args.project_action
    root = Path(args.root).resolve()
    try:
        if not root.is_dir():
            raise ValueError("项目目录需要已存在")
        if action == "watch":
            return _watch(root, args)
        if action == "start":
            return _start(root, args)
        if action == "status":
            return _status(root, _settings(root))
        if action == "mode" and args.mode == "manual":
            # A stop request can be written while the watcher finishes an in-progress batch.
            with panel_lock(root, filename=START_LOCK):
                setting = _settings(root, required=True)
                _save_settings(root, setting | {"mode": "manual"})
            _emit(root, action, "enabled", mode="manual")
            return 0
        with panel_lock(root):
            if action == "enable":
                _check_mode(args.mode)
                cap = args.content_cap_mb
                if not math.isfinite(cap) or cap <= 0:
                    raise ValueError("--content-cap-mb 必须为正的有限值")
                setting = {"schema": 1, "mode": args.mode, "content_cap_mb": cap,
                           "disabled_modules": args.disable_module}
                result = _baseline(root, args, setting, storage=args.storage)
                _save_settings(root, setting)
                return _report_baseline(root, action, setting, result, "enable")
            if action == "disable":
                _settings_path(root).unlink(missing_ok=True)
                _emit(root, action, "disabled")
                return 0
            setting = _settings(root, required=True)
            if action == "mode":
                _check_mode(args.mode)
                _save_settings(root, setting | {"mode": args.mode})
                _emit(root, action, "enabled", mode=args.mode)
                return 0
            if args.reconcile:
                if args.paths:
                    raise ValueError("--reconcile 使用完整范围，请单独调用")
                return _report_baseline(root, action, setting, _baseline(root, args, setting),
                                        "requested")
            if not args.paths:
                raise ValueError("请提供已变动的路径，或用 --reconcile 核验整个项目")
            _report_update(root, action, setting, _update(root, args, setting, args.paths))
            return 0
    except KeyboardInterrupt:
        if action == "watch":
            _emit(root, action, "stopped")
            return 0
        raise
    except ReconcileRequired as exc:
        _emit(root, action, "reconcile-required", message=str(exc), hint=["project", "update", "--reconcile"])
        return 2
    except (OSError, ValueError, PanelConfigError) as exc:
        _emit(root, action, "error", message=str(exc))
        return 2


def _background_worker(root, run_id):
    report = BackgroundReport(run_id)
    args = SimpleNamespace(root=str(root), io_workers=DEFAULT_EXECUTION.io_workers,
                           io_batch_files=DEFAULT_EXECUTION.io_batch_files)
    try:
        return _watch(root, args, background=report)
    except Exception as exc:
        current = read_status(root)
        if current is None or current.get("run_id") == run_id:
            report(root, "watch", "error", message=f"{type(exc).__name__}: {exc}"[:400])
        return 2


if __name__ == "__main__":
    sys.exit(_background_worker(Path(sys.argv[1]).resolve(), sys.argv[2]))
