"""Project existing check results and suggest a next query without reading source or indexes."""

from collections import defaultdict

from wsidx_core.content_profile import node_type_of
from wsidx_core.freshness import brief_status


def suggest_check(query, matches):
    """Use only visible paths, preferring an implementation paired by filename with a test."""
    if not query or not query.strip():
        return {}
    tests, sources = {}, []
    for panel, path in matches:
        if not path.endswith(".py"):
            continue
        stem = path.rsplit("/", 1)[-1][:-3]
        if node_type_of(path)[0] == "test":
            tests.setdefault(stem.removeprefix("test_").removesuffix("_test"), (panel, path))
        elif stem not in ("__init__", "conftest", "setup"):
            sources.append((stem, panel, path))
    if not tests:
        return {}
    # A version number may only occur in tests. Never invent an implementation path.
    panel, path = next(((panel, path) for stem, panel, path in sources if stem in tests),
                       next(iter(tests.values())))
    argv = (["panel", "ask", "--brief", f"--task={query}", "--", "check", f"{panel}:{path}"]
            if panel is not None else ["check", "--brief", f"--task={query}", "--", path])
    return {"next_check": argv}


def _pick(row, *keys):
    return {key: row[key] for key in keys if key in row}


def check_summary(header, rows, *, task_found=False):
    """Keep task evidence separate from graph links and weaker assertion leads."""
    scan = header["behavior_test_search"]
    task = scan.get("task")
    result = {"targets": [], **brief_status(header), "issue_count": header["issue_count"],
              "test_execution": header["test_execution"]}
    if header.get("truncated"):
        result["truncated"] = True
    if task is not None:
        result["task_tests"] = []
        task_found = task_found or bool(task["returned"])
    result["scan"] = _pick(scan, "state", "files_read", "bytes_read", "skipped", "known", "task")
    if task and task_found and not task["returned"]:
        result["scan"]["task"] = {k: v for k, v in task.items() if k != "hint"}
    result["related_known"] = header["related_known"]
    for row in rows:
        section = row["section"]
        if section == "target":
            result["targets"].append(_pick(row, "path", "state", "index_state", "input", "candidates", "line", "message",
                                           "panel_hint"))
        elif section in ("behavior-task", "behavior-task-name"):
            test = _pick(row, "path", "function", "function_line", "line", "snippet", "context", "verification_state",
                         "parameterization")
            if any(block.get("state") == "static" and "cases" not in block
                   for block in test.get("parameterization", ())):
                result["case_hint"] = "在原 check 的 --task 旁加 --cases，查看代表性输入与期望原文。"
            test["match"] = "name-only" if section == "behavior-task-name" else "call-or-string"
            if pytest := row.get("pytest"):
                test["pytest"] = {"verification_state": pytest["verification_state"],
                                  "nodes": [node["nodeid"] for node in pytest["nodes"]]}
                if pytest["truncated"]:
                    test["pytest"].update(known=pytest["known"], truncated=True)
            result["task_tests"].append(test)
        elif section == "related":
            # Task results take priority, but never hide a change or a failed live check.
            if (task_found and row["state"] in ("syntax-ok", "unavailable")
                    and row.get("index_state") == "unchanged"):
                continue
            item = _pick(row, "path", "distance", "state", "index_state", "line", "message")
            item["evidence"] = _pick(row["evidence"], "to", "form", "line", "verification_state", "count")
            result.setdefault("related", []).append(item)
        elif section == "test-run":
            result["validation"] = row
        elif not task_found:
            result.setdefault("assertion_candidates", []).append(
                _pick(row, "path", "basis", "verification_state", "assertions"))
    return result


def brief_panel_checks(statuses, replies, *, task_found):
    """A related panel with no check records has not had its test bodies scanned."""
    records, anchors = defaultdict(list), defaultdict(list)
    for reply in replies:
        panel, row = reply["panel"], reply["record"]
        if reply["section"] == "cross-candidate":
            anchors[panel].append(_pick(row, "from", "line", "target_panel", "target_path", "verification_state"))
        else:
            records[panel].append(row)
    output = []
    for status in statuses:
        panel = status["panel"]
        view = _pick(status, "panel", "path", "state", "generation", "generation_id", "message", "hint",
                     "cross_from_first_hops", "candidates_shown", "check_exit_code", "exit_code")
        view.update(brief_status(status))
        for key in ("external_anchors_capped", "truncated"):
            if status.get(key):
                view[key] = True
        group = records[panel]
        if group and "behavior_test_search" in group[0]:
            view.update(check_summary(group[0], group[1:], task_found=task_found))
            # Panel names are routing aliases, not directory names. Project each file once.
            if panel != "." and "task_tests" in view:
                paths = [test["path"] for test in view["task_tests"]]
                paths.extend(row["path"] for row in view["targets"]
                             if row.get("path") and row.get("index_state") in ("unchanged", "changed", "unknown"))
                if paths:
                    view["workspace_paths"] = {path: f"{status['path']}/{path}" for path in paths}
        elif group:
            view["errors"] = group
        elif "candidates_shown" in status:
            view["scan"] = {"state": "not-requested", "files_read": 0}
        if anchors[panel] and not task_found:
            view["cross_candidates"] = anchors[panel]
        output.append(view)
    return output
