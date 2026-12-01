"""Run an explicit validator and optionally account for its reported test cases."""

import os
from pathlib import Path
import stat
import subprocess
import tempfile

from wsidx_core.content_readers import CONTENT_CAP
from wsidx_core.filesystem_paths import display_path


def _run_validator(root, argv, result, **options):
    try:
        return subprocess.run(argv, cwd=root, **options)
    except OSError as exc:
        if os.name != "nt" or getattr(exc, "winerror", None) != 267 or not root.is_dir():
            raise
    # CreateProcess requires a short working directory even for an extended path.
    # Each junction targets a short, existing path. Never change the parent's cwd.
    import _winapi
    target = Path(display_path(root))
    with tempfile.TemporaryDirectory(prefix="wsidx-cwd-") as scratch:
        alias = Path(target.anchor)
        links = []
        try:
            for part in target.parts[1:]:
                child = alias / part
                if len(str(child).encode("utf-16-le")) // 2 >= 248:
                    link = Path(scratch) / str(len(links))
                    _winapi.CreateJunction(str(alias), str(link))
                    links.append(link)
                    child = link / part
                alias = child
            if not os.path.samefile(alias, root):
                raise OSError("临时工作目录与项目根目录不一致")
            result["cwd_mode"] = "windows-junction"
            return subprocess.run(argv, cwd=alias, **options)
        finally:
            for link in reversed(links):
                link.rmdir()


def _report_stamp(path):
    try:
        current = path.stat()
    except OSError:
        return None
    if not stat.S_ISREG(current.st_mode):
        return None
    return current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns, current.st_ctime_ns


def _junit_evidence(path, before):
    import xml.etree.ElementTree as ET

    current = _report_stamp(path)
    if current is None:
        return {"state": "unreadable"}
    if current == before:
        return {"state": "unchanged"}
    try:
        with path.open("rb") as stream:
            data = stream.read(CONTENT_CAP + 1)
        if len(data) > CONTENT_CAP:
            return {"state": "over-limit"}
        if current != _report_stamp(path):
            return {"state": "changed-during-read"}
        declaration = data.replace(b"\0", b"")
        if b"<!DOCTYPE" in declaration or b"<!ENTITY" in declaration:
            return {"state": "invalid"}
        tree = ET.fromstring(data)
    except OSError:
        return {"state": "unreadable"}
    except (ET.ParseError, ValueError):
        return {"state": "invalid"}
    if tree.tag.rsplit("}", 1)[-1] not in ("testsuites", "testsuite"):
        return {"state": "invalid"}

    counts = {"tests": 0, "skipped": 0, "failures": 0, "errors": 0}
    reported_failure = False
    for suite in tree.iter():
        if suite.tag.rsplit("}", 1)[-1] not in ("testsuite", "testsuites"):
            continue
        try:
            failure_count = int(suite.get("failures", 0))
            error_count = int(suite.get("errors", 0))
        except ValueError:
            return {"state": "invalid"}
        if failure_count < 0 or error_count < 0:
            return {"state": "invalid"}
        reported_failure |= failure_count > 0 or error_count > 0
        for case in suite:
            if case.tag.rsplit("}", 1)[-1] != "testcase":
                continue
            counts["tests"] += 1
            children = {child.tag.rsplit("}", 1)[-1] for child in case}
            if "error" in children:
                counts["errors"] += 1
            elif "failure" in children:
                counts["failures"] += 1
            elif "skipped" in children:
                counts["skipped"] += 1
    return {"state": "observed", "format": "junit", **counts,
            "executed": counts["tests"] - counts["skipped"],
            "reported_failure": reported_failure or bool(counts["failures"] or counts["errors"])}


def run_validation(root, argv, timeout, junit_report=None):
    """Run the caller's argument vector and preserve its exit code and evidence."""
    result = {"rec": "row", "section": "test-run", "exit_code": None,
              "test_evidence": {"state": "unverified"}}
    report = root / junit_report if junit_report else None
    before = _report_stamp(report) if report is not None else None
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        try:
            process = _run_validator(root, argv, result, stdin=subprocess.DEVNULL,
                                     stdout=stdout, stderr=stderr, timeout=timeout, check=False)
            result["exit_code"] = process.returncode
            result["state"] = "passed" if process.returncode == 0 else "failed"
        except subprocess.TimeoutExpired:
            result["state"] = "timed-out"
        except (OSError, ValueError) as exc:
            result.update(state="launch-error", message=str(exc)[:300])
        for stream, key in ((stdout, "stdout_tail"), (stderr, "stderr_tail")):
            stream.seek(max(0, stream.seek(0, 2) - 4096))
            result[key] = stream.read().decode("utf-8", errors="replace")
    if report is not None and result["exit_code"] is not None:
        evidence = _junit_evidence(report, before)
        result["test_evidence"] = evidence
        if result["state"] == "passed":
            if evidence["state"] != "observed":
                result["state"] = "test-report-unverified"
            elif evidence["reported_failure"]:
                result["state"] = "failed"
            elif evidence["executed"] == 0:
                result["state"] = "no-tests"
    return result
