"""Local read scheduling. These options do not participate in index identity."""

import argparse
import hashlib
import json
import os
import sys
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path


PROFILE_SCHEMA = "wsidx.execution.v1"
SCOPES = ("build", "maintain")
LIMITS = {"io_workers": (1, 64), "io_batch_files": (1, 256)}


@dataclass(frozen=True)
class ExecutionOptions:
    io_workers: int = 1
    io_batch_files: int = 64

    def __post_init__(self):
        for field, (low, high) in LIMITS.items():
            value = getattr(self, field)
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"{field} 必须为 {low} 到 {high} 的整数")


DEFAULT_EXECUTION = ExecutionOptions()


def argument_type(field):
    low, high = LIMITS[field]

    def integer(value):
        try:
            result = int(value)
            if low <= result <= high:
                return result
        except ValueError:
            pass
        raise argparse.ArgumentTypeError(f"{field} 必须为 {low} 到 {high} 的整数")

    return integer


def add_execution_options(parser):
    parser.add_argument("--io-workers", type=argument_type("io_workers"),
                        help="本次文件读取与指纹检查的工作线程数（1–64）")
    parser.add_argument("--io-batch-files", type=argument_type("io_batch_files"),
                        help="每个读取任务处理的文件数（1–256，多线程时生效）")


def available_cpus():
    try:
        affinity = os.sched_getaffinity(0)
    except (AttributeError, OSError):
        affinity = None
    return len(affinity) if affinity else (getattr(os, "process_cpu_count", os.cpu_count)() or 1)


def environment_id(root):
    import socket

    root = Path(root).resolve()
    facts = [socket.gethostname(), sys.platform, sys.version, os.path.normcase(sys.executable),
             os.environ.get("PROCESSOR_IDENTIFIER"), os.cpu_count(), available_cpus(),
             root.anchor, root.stat().st_dev]
    return hashlib.sha256(json.dumps(facts, ensure_ascii=True).encode("ascii")).hexdigest()


def profile_path(root, scope):
    if scope not in SCOPES:
        raise ValueError(f"未知调参范围：{scope}")
    root = os.path.normcase(str(Path(root).resolve()))
    key = hashlib.sha256(os.fsencode(root)).hexdigest()
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return base / "wsidx" / "execution" / key / f"{scope}.json"


def load_profile(root, scope):
    """Return the effective options and a status suitable for the tuning CLI."""
    path = profile_path(root, scope)
    try:
        with path.open(encoding="utf-8") as stream:
            data = json.load(stream)
        if not isinstance(data, dict) or data.get("schema") != PROFILE_SCHEMA:
            return DEFAULT_EXECUTION, {"state": "incompatible"}
        if data["environment"] != environment_id(root):
            return DEFAULT_EXECUTION, {"state": "environment-changed"}
        options = ExecutionOptions(**data["options"])
        return options, {"state": "active", "measurement": data.get("measurement")}
    except FileNotFoundError:
        return DEFAULT_EXECUTION, {"state": "default"}
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return DEFAULT_EXECUTION, {"state": "invalid"}


def execution_for(args, scope):
    overrides = {key: value for key in LIMITS if (value := getattr(args, key, None)) is not None}
    if len(overrides) == len(LIMITS):
        return ExecutionOptions(**overrides)
    saved, _ = load_profile(args.root, scope)
    return ExecutionOptions(**(asdict(saved) | overrides)) if overrides else saved


def save_profile(root, scope, options, measurement, environment):
    import tempfile

    path = profile_path(root, scope)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"schema": PROFILE_SCHEMA, "environment": environment,
            "options": asdict(options), "measurement": measurement}
    pending = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".profile-", delete=False
        ) as stream:
            pending = Path(stream.name)
            json.dump(data, stream, ensure_ascii=False)
            stream.write("\n")
        os.replace(pending, path)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)
    return path


def ordered_batches(function, records, options):
    """Process at most one in-flight batch per worker and yield in source order."""
    from concurrent.futures import ThreadPoolExecutor

    batch_size = options.io_batch_files
    starts = iter(range(0, len(records), batch_size))
    with ThreadPoolExecutor(max_workers=options.io_workers) as pool:
        def submit(start):
            return pool.submit(function, records[start:start + batch_size])

        pending = deque(submit(next(starts)) for _ in range(
            min(options.io_workers, (len(records) + batch_size - 1) // batch_size)))
        for start in starts:
            first = pending.popleft()
            result = first.result()
            pending.append(submit(start))
            yield result
        while pending:
            yield pending.popleft().result()
