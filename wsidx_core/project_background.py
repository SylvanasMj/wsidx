"""Launch one low-priority project watcher and keep its latest status."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from time import monotonic, sleep
import uuid

from wsidx_core.atomic_file import retry_permission
from wsidx_core.contracts import INDEX_DIRNAME
from wsidx_core.execution import DEFAULT_EXECUTION


START_LOCK = "project-watch-start.lock"
STATE_FILE = "project-watch.json"


def read_status(root):
    try:
        data = read_project_json(root / INDEX_DIRNAME / STATE_FILE)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("schema") == 1 else None


def read_project_json(path):
    return json.loads(retry_permission(path.read_bytes))


def write_project_json(path, data, *, durable=False):
    pending = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".project-state-", delete=False) as stream:
            pending = Path(stream.name)
            json.dump(data, stream, ensure_ascii=False, separators=(",", ":"))
            stream.write("\n")
            if durable:
                stream.flush()
                os.fsync(stream.fileno())
        retry_permission(os.replace, pending, path)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


def launch(root):
    run_id = uuid.uuid4().hex
    edition = Path(__file__).resolve().parents[1]
    worker = edition / "wsidx_core" / "commands" / "project.py"
    child = subprocess.Popen(
        [sys.executable, "-B", str(worker), str(root), run_id],
        cwd=edition, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS,
    )
    deadline = monotonic() + 8
    try:
        while monotonic() < deadline:
            status = read_status(root)
            if status and status.get("run_id") == run_id:
                if status["state"] in ("starting", "watching"):
                    return status
                raise OSError(status.get("message") or f"后台监听启动失败：{status['state']}")
            if child.poll() is not None:
                raise OSError(f"后台监听启动失败，退出码 {child.returncode}")
            sleep(0.05)
        raise OSError("背景进程未确认目录通知已经就绪")
    except BaseException:
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=4)
        raise


class BackgroundReport:
    def __init__(self, run_id):
        self.data = {"schema": 1, "run_id": run_id, "pid": os.getpid(),
                     "priority": "below-normal", "io_workers": DEFAULT_EXECUTION.io_workers,
                     "updates": 0, "reconciles": 0}

    def __call__(self, root, _action, state, **details):
        audit = details.get("audit", {})
        if "cache" in details:
            self.data["cache"] = details["cache"]
        if "storage" in audit:
            self.data["storage"] = audit["storage"]
            self.data["database"] = audit["database"]
        if state in ("baseline-ready", "baseline-incomplete"):
            self.data["reconciles"] += 1
            self.data["last_reconcile"] = {"reason": details["reason"], "files": details["files"],
                                          "elapsed_ms": details["elapsed_ms"]}
        if state == "updated":
            self.data["updates"] += 1
            self.data["last_update"] = {
                "generation_id": audit["generation_id"], "scope": details["scope"],
                "reported_paths": len(audit["reported_paths"]), "source_reads": len(audit["source_reads"]),
                "source_bytes": audit["source_bytes_read"], "analyzed_sources": len(audit["analyzed_sources"]),
                "added": len(audit["manifest"]["added"]), "removed": len(audit["manifest"]["removed"]),
                "changed": len(audit["manifest"]["changed"]), "directory_scans": audit.get("directory_scans", []),
                "elapsed_ms": details["elapsed_ms"],
                **({"storage_writes": audit["storage_writes"]} if "storage_writes" in audit else {}),
                **{key: audit[key] for key in ("baseline_verification", "baseline_retained_bytes", "relation_work")
                   if key in audit},
            }
        if state == "retrying":
            self.data["pending_commit_retries"] = self.data.get("pending_commit_retries", 0) + 1
            state = "watching" if self.data["reconciles"] else "starting"
        if state in ("updated", "unchanged", "baseline-ready"):
            state = "watching"
        self.data["state"] = state
        if "message" in details:
            self.data["message"] = details["message"]
        write_project_json(root / INDEX_DIRNAME / STATE_FILE, self.data)
