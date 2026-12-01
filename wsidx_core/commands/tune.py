"""Benchmark and save one workspace's local execution settings."""

import hashlib
import json
import math
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import asdict, replace
from pathlib import Path
from statistics import median
from time import perf_counter, process_time

from wsidx_core.contracts import GENERATED_ARTIFACTS, IGNORE_FILE, INDEX_DIRNAME, TUNE_SCRATCH_PREFIX
from wsidx_core.execution import (
    DEFAULT_EXECUTION, LIMITS, SCOPES, ExecutionOptions, available_cpus, environment_id,
    load_profile, profile_path, save_profile,
)
from wsidx_core.file_fingerprint import DEFAULT_CONTENT_CAP_MB
from wsidx_core.freshness import baseline_integrity
from wsidx_core.generation_store import current_index_dir
from wsidx_core.report import emit, note
from wsidx_core.workspace_scan import is_directory_link


WORKLOADS = ("build", "clean", "edit", "add", "reconcile")
FULL_BUILDS = ("build", "reconcile")
TIME_TOLERANCE = 0.05
FIXTURE_MTIME_NS = 1_700_000_000_000_000_000
VARIABLE_META = ("root_hint", "generation", "built_at", "built_at_epoch", "build_seconds")
COMMAND_SCHEMA = {
    "name": "tune", "args": ["status | run | auto | reset"],
    "does": "在同卷隔离副本中测量执行参数，核验索引证据后可保存本机档位。",
}
WORKFLOW = {
    "variables": {
        key: {"range": list(bounds), "default": getattr(DEFAULT_EXECUTION, key),
              "flag": "--" + key.replace("_", "-")}
        for key, bounds in LIMITS.items()
    },
    "inspect": ["tune", "status"],
    "automatic": ["tune", "auto", "--workload", "reconcile"],
    "measure": ["tune", "run", "--workload", "edit", "--vary", "io_workers"],
    "vary_batch_after_workers": ["tune", "run", "--workload", "edit",
                                  "--vary", "io_batch_files", "--base-io-workers", "<measured winner>"],
    "activate": "加 --apply 保存验收通过的档位。build 和 ensure --rebuild 读 build 档，"
                "panel maintain 与 project 建立基线读 maintain 档。",
    "reset": ["tune", "reset", "--scope", "all"],
    "conditions": "同一批文件、模块、内容上限和旧代际副本。只改变 --vary 选择的参数，轮换测试顺序。",
    "selection": "每轮证据必须与串行参考一致。按耗时中位数排序，与最快档相差 5% 以内时优先使用较少线程和较小批次。",
    "auto_selection": "在同一份隔离样本上依次测试线程数和批次，并复测入选组合与默认串行档。",
    "local_updates": "project 按路径更新的耗时可从该命令的审计观察。调参档应用于完整基线和全范围维护。",
    "scope": "按本机、Python 运行环境、工作区和卷匹配。命令行参数优先，过期或未配置时使用默认值。",
    "result": {
        "recommended": "meta 行的推荐参数，无法选择时为 null",
        "samples": "每个 row 对应一个档位，包含证据对拍、时间、峰值内存和逐次记录",
        "exit_codes": {"0": "操作成功或得到合格档位", "2": "参数、样本或测量未通过"},
    },
}


class TuneError(ValueError):
    pass


def add_tune_parser(sub):
    tune = sub.add_parser("tune", help="对拍试验并校准本机的索引读取参数")
    actions = tune.add_subparsers(dest="tune_action", required=True)
    actions.add_parser("status", help="读取当前工作区生效的本机档位")
    reset = actions.add_parser("reset", help="删除当前工作区的本机调参档位")
    reset.add_argument("--scope", choices=(*SCOPES, "all"), default="all")

    run = actions.add_parser("run", help="在同卷上测量，每轮只改变一个参数")
    run.add_argument("--vary", choices=tuple(LIMITS), default="io_workers")
    run.add_argument("--values", type=int, nargs="+", help="要比较的参数值，基线自动加入")
    run.add_argument("--base-io-workers", type=int, default=DEFAULT_EXECUTION.io_workers)
    run.add_argument("--base-io-batch-files", type=int, default=DEFAULT_EXECUTION.io_batch_files)
    _add_study_options(run, default_workload="edit", default_files=256)
    auto = actions.add_parser("auto", help="自动测量线程与批次，复测并推荐合格档位")
    auto.add_argument("--workers", type=int, nargs="+", help="指定待测线程数，默认按可用 CPU 选取")
    auto.add_argument("--batches", type=int, nargs="+", help="指定待测批次，默认 16、32、64、128")
    _add_study_options(auto, default_workload="build", default_files=1024)


def _add_study_options(parser, *, default_workload, default_files):
    parser.add_argument("--workload", choices=WORKLOADS, default=default_workload,
                        help="常规构建、无变化、修改、新增或项目全量校准")
    fixture = parser.add_mutually_exclusive_group()
    fixture.add_argument("--files", type=int, default=default_files, help="合成样本的文件数")
    fixture.add_argument("--fixture", type=Path, help="从指定样本目录复制该范围可索引的普通文件")
    parser.add_argument("--repeats", type=int, default=3, help="每组独立运行次数，至少为 2")
    parser.add_argument("--timeout", type=float, default=180.0, help="单次索引运行的超时秒数")
    parser.add_argument("--content-cap-mb", type=float, default=DEFAULT_CONTENT_CAP_MB)
    parser.add_argument("--max-peak-mib", type=float, help="淘汰超过实测峰值内存预算的档位")
    parser.add_argument("--apply", action="store_true", help="通过证据和预算验收后保存胜出档位")


def _validate_study(args):
    if args.repeats < 2 or (args.fixture is None and args.files < 2):
        raise TuneError("--repeats 和合成样本的 --files 至少为 2")
    for flag, value in (("--timeout", args.timeout), ("--content-cap-mb", args.content_cap_mb),
                        ("--max-peak-mib", args.max_peak_mib)):
        if value is not None and (not math.isfinite(value) or value <= 0):
            raise TuneError(f"{flag} 必须为正的有限值")


def _validated_options(args):
    base = ExecutionOptions(args.base_io_workers, args.base_io_batch_files)
    if args.vary == "io_batch_files" and base.io_workers < 2:
        raise TuneError("测试批次大小时需要用 --base-io-workers 固定至少 2 个线程")
    if args.values is not None:
        values = args.values
    elif args.vary == "io_workers":
        values = [number for number in (1, 2, 4, 8, 16) if number <= available_cpus()]
        if len(values) == 1:
            values.append(2)
    else:
        values = [16, 32, 64, 128, 256]
    options = _vary(base, args.vary, values)
    if len(options) < 2:
        raise TuneError("请至少提供一个与基线不同的参数值")
    return options


def _vary(base, field, values):
    return [base, *(replace(base, **{field: value})
                    for value in sorted(set(values) - {getattr(base, field)}))]


def _prepare_fixture(seed, args):
    if args.fixture is None:
        for index in range(args.files - 1):
            if index % 5 == 0:
                relative, data = f"fixtures/item_{index}.bin", b"\0\x81\xff\x03" * 1024
            elif index % 5 == 1:
                relative = f"docs/guide_{index}.md"
                data = (f"See `../src/unit_{index + 1}.py` for the entry point.\n" * 48).encode()
            else:
                relative = f"src/unit_{index}.py"
                data = ("from wsidx_calibration_probe import VALUE\n"
                        + "def compute(value):\n    return value + VALUE\n"
                        + "# local configuration and dependency reference\n" * (32 + index % 96)).encode()
            destination = seed / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)
            os.utime(destination, ns=(FIXTURE_MTIME_NS, FIXTURE_MTIME_NS))
    else:
        from wsidx_core.build_pipeline import scan_workspace
        from wsidx_core.panels import panel_boundaries
        from wsidx_core.workspace_scan import load_ignore

        source = args.fixture.resolve(strict=True)
        if not source.is_dir():
            raise TuneError("--fixture 需要指定样本目录")
        scan = scan_workspace(source, load_ignore(source), panel_boundaries(source))
        if scan["diagnostics"]["enumeration_errors"] or not scan["files"]:
            raise TuneError("样本目录没有完整枚举到可索引文件")
        for relative, original in scan["files"]:
            if relative == IGNORE_FILE:
                continue
            if not stat.S_ISREG(os.lstat(original).st_mode):
                raise TuneError(f"样本中需要使用普通文件：{relative}")
            destination = seed / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists():
                raise TuneError(f"目标卷中的样本路径冲突：{relative}")
            shutil.copy2(original, destination)

    probe = seed / "wsidx_calibration_probe.py"
    while probe.exists():
        probe = probe.with_name("_" + probe.name)
    probe.write_bytes(b"VALUE = 1\n")
    os.utime(probe, ns=(FIXTURE_MTIME_NS, FIXTURE_MTIME_NS))
    return probe.name


def _peak_mib():
    if sys.platform in ("linux", "darwin"):
        import resource

        scale = 2**20 if sys.platform == "darwin" else 1024
        return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / scale, 3)
    if sys.platform != "win32":
        return None

    import ctypes
    from ctypes import wintypes

    class Counters(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                    *[(name, ctypes.c_size_t) for name in (
                        "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
                        "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage",
                        "PagefileUsage", "PeakPagefileUsage")]]

    current = ctypes.WinDLL("kernel32").GetCurrentProcess
    current.restype = wintypes.HANDLE
    memory = ctypes.WinDLL("psapi").GetProcessMemoryInfo
    memory.argtypes = (wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD)
    memory.restype = wintypes.BOOL
    counters = Counters()
    counters.cb = ctypes.sizeof(counters)
    return round(counters.PeakWorkingSetSize / 2**20, 3) if memory(current(), ctypes.byref(counters), counters.cb) else None


def _run_index(root, options, args, *, force=False):
    argv = ["--root", str(root)]
    for module in args.disable_module:
        argv.extend(("--disable-module", module))
    if args.workload == "reconcile":
        argv.extend(("project", "enable"))
    else:
        argv.extend(("build",) if args.workload == "build" else ("panel", "maintain"))
    if force and args.workload != "reconcile":
        argv.append("--force")
    argv.extend(("--content-cap-mb", str(args.content_cap_mb), "--io-workers",
                 str(options.io_workers), "--io-batch-files", str(options.io_batch_files)))
    start = perf_counter()
    try:
        process = subprocess.run(
            [sys.executable, "-B", "-m", __spec__.name, *argv],
            cwd=Path(__file__).resolve().parents[2],
            env=os.environ | {"PYTHONIOENCODING": "utf-8", "PYTHONHASHSEED": "0"},
            capture_output=True, encoding="utf-8", errors="replace", timeout=args.timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise TuneError(f"索引进程超时（{args.timeout:g} 秒）") from exc
    wall = round((perf_counter() - start) * 1000, 3)
    if process.returncode:
        message = (process.stderr.strip() or process.stdout.strip()).splitlines()
        raise TuneError(f"索引进程返回 {process.returncode}：{message[-1][:240] if message else '无诊断'}")
    records = [json.loads(line) for line in process.stdout.splitlines()]
    measured = records[-1]
    if measured.pop("rec") != "tune-sample":
        raise TuneError("索引进程缺少测量记录")
    return records[0], {"wall_ms": wall, **measured}


def _evidence(root):
    active = Path(current_index_dir(root))
    meta = json.loads((active / "meta.json").read_text(encoding="utf-8"))
    if baseline_integrity(meta) != "complete":
        raise TuneError("隔离样本的索引覆盖不完整")
    normalized = {key: value for key, value in meta.items() if key not in VARIABLE_META}
    evidence = {"meta.json": hashlib.sha256(json.dumps(
        normalized, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()}
    for name in GENERATED_ARTIFACTS:
        if name != "meta.json":
            digest = hashlib.sha256()
            with (active / name).open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            evidence[name] = digest.hexdigest()
    project_digest = meta.get("project_dependencies_sha256")
    if project_digest is not None:
        from wsidx_core.project_index import SIDECAR

        actual = hashlib.sha256((active / SIDECAR).read_bytes()).hexdigest()
        if actual != project_digest:
            raise TuneError("项目维护记录与索引代际不一致")
        evidence[SIDECAR] = actual
    return evidence, meta


def _test_sample(root, probe_name, added_file, options, args, original):
    if args.workload == "edit":
        probe = root / probe_name
        before = probe.stat()
        probe.write_bytes(b"VALUE = 2\n")
        os.utime(probe, ns=(before.st_atime_ns, before.st_mtime_ns))
    elif args.workload == "add":
        probe_mtime = (root / probe_name).stat().st_mtime_ns
        added = root / added_file
        added.write_bytes(f"from {Path(probe_name).stem} import VALUE\n".encode("utf-8"))
        os.utime(added, ns=(probe_mtime, probe_mtime))
    header, measurement = _run_index(root, options, args, force=args.workload == "build")
    evidence, meta = _evidence(root)
    if args.workload == "clean":
        if header.get("state") != "consistent" or evidence != original:
            raise TuneError("无变更样本没有保留旧代际的完整证据")
    elif original is not None and (not header.get("rebuilt") or evidence == original):
        raise TuneError("改动样本没有发布新的索引证据")
    if args.workload == "edit" and not meta["incremental"]["applied"]:
        raise TuneError("同大小编辑样本没有进入增量关系构建")
    return {**measurement, "evidence": evidence}, {"files": meta["files"], "edges": meta["edges"]}


def _summarize(options, samples, baseline, max_peak_mib):
    good_runs = [sample for sample in samples if "evidence" in sample]
    for sample in good_runs:
        evidence = sample.pop("evidence")
        sample["evidence_diff"] = sorted(
            key for key in evidence.keys() | baseline.keys() if baseline.get(key) != evidence.get(key))
    equal = len(good_runs) == len(samples) and all(not sample["evidence_diff"] for sample in good_runs)
    peaks = [sample["peak_rss_mib"] for sample in good_runs]
    peak = max(peaks) if peaks and None not in peaks else None
    within_budget = max_peak_mib is None or (peak is not None and peak <= max_peak_mib)
    return {"rec": "row", "options": asdict(options), "evidence_equal": equal,
            "memory_within_budget": within_budget, "eligible": equal and within_budget,
            "median_wall_ms": median(sample["wall_ms"] for sample in good_runs) if good_runs else None,
            "median_cpu_ms": median(sample["cpu_ms"] for sample in good_runs) if good_runs else None,
            "max_peak_rss_mib": peak, "samples": samples}


@contextmanager
def _calibration_fixture(root, args):
    base = root / INDEX_DIRNAME
    base.mkdir(exist_ok=True)
    if is_directory_link(base) or base.resolve().parent != root or base.stat().st_dev != root.stat().st_dev:
        raise TuneError(f"调参需要一个位于工作区所在卷的普通目录：{base}")
    with tempfile.TemporaryDirectory(prefix=TUNE_SCRATCH_PREFIX, dir=base) as temporary:
        scratch = Path(temporary)
        seed = scratch / "seed"
        seed.mkdir()
        probe = _prepare_fixture(seed, args)
        added = "wsidx_calibration_added.py"
        while (seed / added).exists():
            added = "_" + added
        original = None
        if args.workload not in FULL_BUILDS:
            _run_index(seed, DEFAULT_EXECUTION, args, force=True)
            original, _ = _evidence(seed)
        yield seed, probe, added, original


def _measure(fixture, args, options, field=None, baseline=None):
    seed, probe, added, original = fixture
    measurements = {option: [] for option in options}
    counts = {}
    order = []
    if baseline is None and options[0].io_workers > 1:
        with tempfile.TemporaryDirectory(prefix="reference-", dir=seed.parent) as temporary:
            reference = Path(temporary) / "workspace"
            shutil.copytree(seed, reference)
            sample, _ = _test_sample(reference, probe, added, DEFAULT_EXECUTION, args, original)
            baseline = sample["evidence"]
    for repeat in range(args.repeats):
        offset = repeat % len(options)
        for option in options[offset:] + options[:offset]:
            order.append(getattr(option, field) if field else asdict(option))
            with tempfile.TemporaryDirectory(prefix="run-", dir=seed.parent) as run:
                sample = Path(run) / "workspace"
                shutil.copytree(seed, sample)
                try:
                    timing, sizes = _test_sample(sample, probe, added, option, args, original)
                    counts.setdefault(option, sizes)
                except (OSError, ValueError, TypeError, KeyError, IndexError) as exc:
                    timing = {"error": str(exc)}
                measurements[option].append(timing)

    if baseline is None:
        baseline = next((sample["evidence"] for sample in measurements[options[0]] if "evidence" in sample), {})
    rows = [_summarize(option, measurements[option], baseline, args.max_peak_mib) for option in options]
    return rows, baseline, counts.get(options[0]), order


def _choice(rows):
    eligible = [row for row in rows if row["eligible"]] if rows[0]["evidence_equal"] else []
    if not eligible:
        return None, None
    fastest = min(eligible, key=lambda row: row["median_wall_ms"])
    near = [row for row in eligible
            if row["median_wall_ms"] <= fastest["median_wall_ms"] * (1 + TIME_TOLERANCE)]
    winner = min(near, key=lambda row: (row["options"]["io_workers"], row["options"]["io_batch_files"]))
    return winner, fastest


def _auto(fixture, args):
    workers = args.workers or [value for value in (1, 2, 4, 8, 16, 32)
                              if value <= available_cpus()]
    batches = args.batches or [16, 32, 64, 128]
    # Validate both candidate lists before starting the first sweep.
    for batch in batches:
        ExecutionOptions(1, batch)
    options = _vary(DEFAULT_EXECUTION, "io_workers", workers)
    note("tune auto 正在对比读取线程")
    rows, evidence, counts, order = _measure(fixture, args, options, "io_workers")
    worker, fastest_worker = _choice(rows)
    stages = {"workers": {"run_order": order, "recommended": worker["options"] if worker else None}}
    all_rows = [row | {"stage": "workers"} for row in rows]
    if worker is None:
        return rows, evidence, counts, order, stages, all_rows

    finalists = [DEFAULT_EXECUTION, ExecutionOptions(**worker["options"]),
                 ExecutionOptions(**fastest_worker["options"])]
    parallel = [row for row in rows if row["eligible"] and row["options"]["io_workers"] > 1]
    if parallel:
        seed = worker if worker in parallel else min(parallel, key=lambda row: row["median_wall_ms"])
        chosen_threads = ExecutionOptions(**seed["options"])
        options = _vary(chosen_threads, "io_batch_files", batches)
        note("tune auto 正在对比每批文件数")
        batch_rows, _, _, batch_order = _measure(fixture, args, options, "io_batch_files", evidence)
        batch, fastest_batch = _choice(batch_rows)
        stages["batches"] = {"run_order": batch_order, "recommended": batch["options"] if batch else None}
        all_rows.extend(row | {"stage": "batches"} for row in batch_rows)
        if batch:
            finalists.extend((ExecutionOptions(**batch["options"]), ExecutionOptions(**fastest_batch["options"])))
    options = list(dict.fromkeys(finalists))
    note("tune auto 正在与默认档复测入选组合")
    rows, _, _, order = _measure(fixture, args, options, baseline=evidence)
    winner, _ = _choice(rows)
    stages["confirmation"] = {"run_order": order, "recommended": winner["options"] if winner else None}
    all_rows.extend(row | {"stage": "confirmation"} for row in rows)
    return rows, evidence, counts, order, stages, all_rows


def cmd_tune(args):
    action = args.tune_action
    header = {"rec": "meta", "cmd": f"tune {action}"}
    try:
        root = Path(args.root).resolve(strict=True)
        if not root.is_dir():
            raise TuneError("工作区需要是已存在的目录")
        if action == "status":
            profiles = {}
            for scope in SCOPES:
                effective, status = load_profile(root, scope)
                profiles[scope] = {**status, "options": asdict(effective)}
            emit({**header, "logical_cpus_available": available_cpus(), "profiles": profiles})
            return 0
        if action == "reset":
            scopes = SCOPES if args.scope == "all" else (args.scope,)
            for scope in scopes:
                profile_path(root, scope).unlink(missing_ok=True)
            emit({**header, "scopes": list(scopes), "state": "default"})
            return 0

        _validate_study(args)
        options = _validated_options(args) if action == "run" else None
        environment = environment_id(root)
        start = perf_counter()
        with _calibration_fixture(root, args) as fixture:
            if action == "auto":
                rows, evidence, counts, order, stages, outputs = _auto(fixture, args)
            else:
                rows, evidence, counts, order = _measure(fixture, args, options, args.vary)
                stages, outputs = None, rows
        calibration_ms = round((perf_counter() - start) * 1000, 3)
        scope = "build" if args.workload == "build" else "maintain"
        best, fastest = _choice(rows)
        measurement = {
            "scope": scope, "workload": args.workload, "fixture": "synthetic" if args.fixture is None else "copy",
            "counts": counts, "repeats": args.repeats, "vary": getattr(args, "vary", "auto"), "run_order": order,
            "baseline_options": rows[0]["options"], "serial_reference_evidence": evidence,
            "comparison": "byte_equal_except_meta_clock_and_identity", "disk_cache": "after_fixture_copy",
            "content_cap_mb": args.content_cap_mb, "disabled_modules": args.disable_module,
            "max_peak_mib": args.max_peak_mib,
        }
        applied = None
        if best is not None and args.apply:
            if environment != environment_id(root):
                raise TuneError("测量期间运行环境发生变化，请重测后再应用")
            selected = {**measurement, "median_wall_ms": best["median_wall_ms"],
                        "baseline_wall_ms": rows[0]["median_wall_ms"],
                        "max_peak_rss_mib": best["max_peak_rss_mib"]}
            applied = save_profile(root, scope, ExecutionOptions(**best["options"]), selected, environment)
        state = ("baseline-unstable" if not rows[0]["evidence_equal"] else
                 "no-eligible-profile" if best is None else "applied" if applied else "measured")
        emit({**header, **measurement, "state": state,
              **({"stages": stages, "fastest": fastest["options"] if fastest else None} if stages else {}),
              "selection_tolerance": TIME_TOLERANCE, "calibration_wall_ms": calibration_ms,
              "recommended": best["options"] if best else None,
              "applied_profile": str(applied) if applied else None})
        for row in outputs:
            emit(row)
        return 0 if best is not None else 2
    except (OSError, ValueError) as exc:
        emit({**header, "state": "error", "message": str(exc), "exit_code": 2})
        return 2


if __name__ == "__main__":
    start_cpu = process_time()
    from wsidx_core.cli import main

    exit_code = main()
    cpu_ms = round((process_time() - start_cpu) * 1000, 3)
    emit({"rec": "tune-sample", "cpu_ms": cpu_ms, "peak_rss_mib": _peak_mib()})
    sys.exit(exit_code)
