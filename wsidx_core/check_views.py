"""Project existing check results and suggest a next query without reading source or indexes."""

from collections import defaultdict

from wsidx_core.check_arguments import brief_command
from wsidx_core.content_profile import node_type_of
from wsidx_core.freshness import brief_status


def check_pair(matches):
    """Pair distinct paths in caller order. A shared basename alone is only a lead."""
    tests, sources = defaultdict(list), defaultdict(list)
    for panel, path in dict.fromkeys(matches):
        if not path.endswith(".py"):
            continue
        stem = path.rsplit("/", 1)[-1][:-3]
        if node_type_of(path)[0] == "test":
            tests[stem.removeprefix("test_").removesuffix("_test")].append((panel, path))
        elif stem not in ("__init__", "conftest", "setup"):
            sources[stem].append((panel, path))
    for stem, paths in sources.items():
        if len(paths) == 1 and len(tests.get(stem, ())) == 1:
            return paths[0], tests[stem][0]
    if tests:
        return None, next(iter(tests.values()))[0]


def suggest_check(query, matches, *, prefix=(), local=False):
    """Only use visible paths in a CLI suggestion."""
    if not query or not query.strip() or not (pair := check_pair(matches)):
        return {}
    panel, path = pair[0] or pair[1]
    target = f"{panel}:{path}" if panel is not None else path
    return {"next_check": brief_command("check", target, panel=panel is not None, task=query,
                                        prefix=prefix, local=local)}


def _pick(row, *keys):
    return {key: row[key] for key in keys if key in row}


def check_summary(header, rows, *, task_found=False, directory=".", prefix=()):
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
            if (row.get("case_lookup", {}).get("state") == "not-found"
                    and task.get("case_lookup", {}).get("returned")
                    and not any("cases" in b for b in row.get("parameterization", ()))):
                result["omitted_nonmatches"] = result.get("omitted_nonmatches", 0) + 1
                continue
            test = _pick(row, "path", "function", "function_line", "line", "snippet", "context", "verification_state",
                         "bindings", "case_lookup")
            # function and function_line already identify the enclosing method.
            if owner := row.get("owner", {}).get("class"):
                test["class_line"] = owner["line"]
            if blocks := row.get("parameterization"):
                test["parameterization"] = [dict(block) for block in blocks]
                for block in test["parameterization"]:
                    if block.get("truncated") or block.get("state") in ("partial", "unresolved"):
                        path = test["path"] if directory == "." else f"{directory}/{test['path']}"
                        if path.startswith("-"):
                            path = "./" + path
                        block["next_line"] = [*prefix, "line", path, str(block["start_line"]),
                                              "--end-line", str(block["end_line"])]
                        result["range_hint"] = "按 next_line 查看当前原文。已知输入可用 --case-value 精确查找。"
                    elif "cases" not in block and "case_lookup" not in test:
                        result["case_hint"] = "加 --cases 看样例，或用 --case-value 指定输入。"
            test["match"] = "name-only" if section == "behavior-task-name" else "call-or-string"
            if pytest := row.get("pytest"):
                test["pytest"] = {"verification_state": pytest["verification_state"],
                                  "nodes": [node["nodeid"] for node in pytest["nodes"]]}
                if directory != "." and test["pytest"]["nodes"]:
                    test["pytest"]["workspace_nodes"] = [
                        f"{directory}/{node}" for node in test["pytest"]["nodes"]
                    ]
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


def brief_panel_checks(statuses, replies, *, task_found, prefix=()):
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
            view.update(check_summary(group[0], group[1:], task_found=task_found,
                                      directory=status.get("path", "."), prefix=prefix))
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
