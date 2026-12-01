"""Bounded test selection from Python assertions, CLI invocations and indexed imports."""

import ast
import io
import re
import tokenize
from pathlib import Path

from wsidx_core.content_profile import node_type_of
from wsidx_core.filesystem_paths import long_path


_LABEL = re.compile(rb"""(["'])([a-z][a-z0-9]{1,30}(?:-[a-z0-9]{1,30})+)\1""")
_ARG_LITERAL = re.compile(rb"""(?=(["'])([\w./\\\x80-\xff -]+)\1)""")
_MAX_FILES = 64
_MAX_BYTES = 1024 * 1024
_RUNNERS = {"subprocess.run", "subprocess.check_output", "subprocess.check_call", "subprocess.call", "subprocess.Popen"}


def labels(data):
    return {match[2] for match in _LABEL.finditer(data)}


def _module_bindings(tree):
    """Use globally unique bindings only. Shadowed names still get literal-only hints."""
    bindings = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.alias):
            if node.name == "*":
                return {}, {}
            name = node.asname or node.name.split(".")[0]
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            name = node.id
        elif (isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del))
              and isinstance(node.value, ast.Name)):
            name = node.value.id
        elif isinstance(node, ast.arg):
            name = node.arg
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler,
                               ast.MatchAs, ast.MatchStar)):
            name = node.name
        elif isinstance(node, ast.MatchMapping):
            name = node.rest
        else:
            continue
        bindings[name] = None if name in bindings else node
    names, helpers = {}, {}
    for node in tree.body:
        if isinstance(node, ast.Import):
            names.update((a.asname or a.name, a.name) for a in node.names if a.name in ("sys", "subprocess")
                         and bindings.get(a.asname or a.name) is a)
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module in ("sys", "subprocess"):
            names.update((a.asname or a.name, node.module + "." + a.name) for a in node.names
                         if bindings.get(a.asname or a.name) is a)
        elif isinstance(node, ast.FunctionDef) and bindings.get(node.name) is node and not node.decorator_list:
            helpers[node.name] = node
    return names, helpers


def _qualified(node, names):
    if isinstance(node, ast.Name):
        return names.get(node.id)
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in names:
        return names[node.value.id] + "." + node.attr
    return None


def _text(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _launch(node, names, entries, records):
    if _qualified(node.func, names) not in _RUNNERS:
        return None
    if any(kw.arg in (None, "cwd", "env", "executable", "shell") for kw in node.keywords):
        return None
    args = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == "args"), None)
    if not isinstance(args, (ast.List, ast.Tuple)) or len(args.elts) < 2:
        return None
    interpreter, *argv = args.elts
    if _qualified(interpreter, names) != "sys.executable" and _text(interpreter) not in ("python", "python3"):
        return None
    it = iter(_text(arg) for arg in argv)
    argument = next((arg for arg in it if arg not in ("-B", "-u", "-O", "-OO", "-q")), None)
    if argument == "-m":
        module = next(it, None)
        if not module or not all(part.isidentifier() for part in module.split(".")):
            return None
        stem = module.replace(".", "/")
        if stem + ".py" in records and stem + "/__init__.py" in records:
            return None
        paths = [path for path in (stem + ".py", stem + "/__main__.py") if path in records]
        if len(paths) != 1:
            return None
        target = paths[0]
    elif argument:
        target = argument.replace("\\", "/").removeprefix("./")
    else:
        return None
    if target in entries:
        result = {"path": target, "line": node.lineno}
        if entries[target]:
            result["indexed_import"] = entries[target]
        return result
    return None


def _may_name_entry(data, entries):
    for match in _ARG_LITERAL.finditer(data):
        word = match[2].decode("utf-8", errors="replace").replace("\\\\", "/").replace("\\", "/").removeprefix("./")
        if word in entries:
            return True
        stem = word.replace(".", "/")
        if stem + ".py" in entries or stem + "/__main__.py" in entries:
            return True
    return False


def _literal_statements(data, wanted):
    """Parse only logical statements containing an assertion and a relevant string."""
    lines = data.splitlines(keepends=True)
    statements = []
    start = None
    assertion = match = False
    for token in tokenize.tokenize(io.BytesIO(data).readline):
        if token.type == tokenize.NAME:
            if start is None:
                start = token.start[0]
            assertion |= token.string.startswith("assert")
        elif token.type == tokenize.STRING:
            match |= token.string.lstrip("rRuU").strip("'\x22") in wanted
        elif token.type == tokenize.NEWLINE:
            if start is not None and assertion and match:
                body = b"".join(lines[start - 1:token.end[0]]).lstrip()
                try:
                    statement = ast.parse(body)
                except (SyntaxError, ValueError, RecursionError):
                    # A compound header can contain an assertion in a with clause.
                    return [(ast.parse(data), 0)]
                statements.append((statement, start - 1))
            start = None
            assertion = match = False
    return statements


def _evidence(data, contracts, entries, records):
    if b"assert" not in data:
        return [], False
    wanted = {label.decode("ascii") for label in contracts.intersection(labels(data))}
    native = (b"subprocess" in data and "subprocess.py" not in records and "subprocess/__init__.py" not in records
              and _may_name_entry(data, entries))
    if not wanted and not native:
        return [], False
    try:
        if native:
            tree = ast.parse(data)
            statements = [(tree, 0)]
            names, definitions = _module_bindings(tree)
        else:
            statements = _literal_statements(data, wanted)
            names, definitions = {}, {}
    except (SyntaxError, ValueError, RecursionError, tokenize.TokenError, UnicodeError):
        return None, False

    def direct_launch(expr):
        for node in ast.walk(expr):
            if isinstance(node, ast.Call) and (launch := _launch(node, names, entries, records)):
                return launch
        return None

    # Only follow returns of a named module-level helper called by the assertion.
    # An unrelated test in the same file may run a different executable.
    helpers = {}
    for name, fn in definitions.items():
        for stmt in fn.body:
            if isinstance(stmt, ast.Return) and stmt.value and (launch := direct_launch(stmt.value)):
                helpers[name] = launch

    found = []
    nodes = ((node, offset) for statement, offset in statements for node in ast.walk(statement))
    for node, offset in nodes:
        if isinstance(node, ast.Assert):
            args = [node.test]
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
              and node.func.attr.startswith("assert")):
            args = node.args[:1] if node.func.attr in ("assertTrue", "assertFalse", "assertIsNone",
                                                        "assertIsNotNone") else node.args[:2]
        else:
            continue
        literal = None
        launch = None
        for arg in args:
            for child in ast.walk(arg):
                if literal is None and _text(child) in wanted:
                    literal = child
                if launch is None and isinstance(child, ast.Call):
                    launch = _launch(child, names, entries, records)
                    if launch is None and isinstance(child.func, ast.Name):
                        launch = helpers.get(child.func.id)
        if literal is not None or launch:
            row = {"line": node.lineno + offset}
            if literal is not None:
                row["literal"] = literal.value
                if literal.lineno != node.lineno:
                    row["literal_line"] = literal.lineno + offset
            if launch:
                row["launch"] = launch
            found.append(row)
    found.sort(key=lambda r: ("launch" not in r, r["line"]))
    return found[:5], bool(found and "launch" in found[0])


def find_behavior_tests(root, records, contracts, limit, *, entries, named_entry):
    scope = {"basis": "python-assertions", "files_read": 0, "bytes_read": 0, "known": 0, "linked": 0, "literal_only": 0,
             "scope": "indexed-python-test-paths", "skipped": 0}
    hits = []
    if not entries or not (contracts or named_entry):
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
        evidence, launches = _evidence(data, contracts, entries, records)
        if evidence is None:
            scope["skipped"] += 1
            continue
        if evidence:
            basis = ("assertion-and-cli-launch" if launches else
                     "indexed-path-and-assertion" if path in entries else "shared-literal-only")
            hits.append({"rec": "row", "section": "behavior-test", "verification_state": "candidate",
                         "path": path, "basis": basis, "assertions": evidence})
    hits.sort(key=lambda row: (row["basis"] == "shared-literal-only", row["path"]))
    primary = sum(row["basis"] != "shared-literal-only" for row in hits)
    if primary:
        for row in hits[primary:]:
            row["section"] = "behavior-literal"
    scope.update(known=len(hits), linked=primary, literal_only=len(hits) - primary)
    return hits[:limit], scope
