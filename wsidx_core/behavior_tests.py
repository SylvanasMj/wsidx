"""Bounded hints from assertions that mention a source file's literal protocol values."""

import ast
import re
from pathlib import Path

from wsidx_core.content_profile import node_type_of
from wsidx_core.filesystem_paths import long_path


_LABEL = re.compile(rb"""(["'])([a-z][a-z0-9]{1,30}(?:-[a-z0-9]{1,30})+)\1""")
_ASSERT = re.compile(rb"\bassert(?:[A-Z][A-Za-z0-9_]*)?\b")
_MAX_FILES = 64
_MAX_BYTES = 1024 * 1024


def labels(data):
    return {match[2] for match in _LABEL.finditer(data)}


def _asserted_label(line, contracts):
    if not _ASSERT.search(line) or not (matched := contracts.intersection(labels(line))):
        return None
    try:
        statement = ast.parse(line.lstrip())
    except (SyntaxError, ValueError, RecursionError):
        return None
    wanted = {word.decode("ascii") for word in matched}
    for node in ast.walk(statement):
        call = (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr.startswith("assert"))
        if isinstance(node, ast.Assert) or call:
            for arg in ast.walk(node):
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value in wanted:
                    return arg.value
    return None


def find_behavior_tests(root, records, contracts, limit):
    scope = {"basis": "shared-literal-in-assertion", "files_read": 0, "bytes_read": 0, "known": 0,
             "scope": "indexed-python-test-paths", "skipped": 0}
    hits = []
    if not contracts:
        return hits, scope
    root = Path(long_path(root))
    paths = sorted(path for path in records if path.endswith(".py") and node_type_of(path)[0] == "test")
    scope["skipped"] = max(0, len(paths) - _MAX_FILES)
    for path in paths[:_MAX_FILES]:
        remaining = _MAX_BYTES - scope["bytes_read"]
        if remaining < 2:
            scope["skipped"] += 1
            continue
        file = root / path
        try:
            if not file.resolve(strict=True).is_relative_to(root):
                scope["skipped"] += 1
                continue
            with file.open("rb") as stream:
                budget = min(remaining - 1, 128 * 1024)
                data = stream.read(budget + 1)
        except (OSError, RuntimeError):
            scope["skipped"] += 1
            continue
        scope["files_read"] += 1
        scope["bytes_read"] += len(data)
        if len(data) > budget:
            scope["skipped"] += 1
            continue
        evidence = []
        for number, line in enumerate(data.splitlines(), 1):
            if literal := _asserted_label(line, contracts):
                evidence.append({"line": number, "literal": literal})
                if len(evidence) == 5:
                    break
        if evidence:
            hits.append({"rec": "row", "section": "behavior-test", "verification_state": "candidate",
                         "path": path, "assertions": evidence})
    scope["known"] = len(hits)
    return hits[:limit], scope
