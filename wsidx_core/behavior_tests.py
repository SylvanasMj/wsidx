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


def _assertion_args(node):
    if isinstance(node, ast.Assert):
        return [node.test]
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr.startswith("assert")):
        unary = node.func.attr in ("assertTrue", "assertFalse", "assertIsNone", "assertIsNotNone")
        return node.args[:1 if unary else 2]
    return ()


def _result_source(expr):
    """Unwrap common subprocess output projections without following arbitrary calls."""
    while True:
        if isinstance(expr, ast.Attribute) and expr.attr in ("stdout", "stderr", "returncode"):
            expr = expr.value
        elif (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute)
              and expr.func.attr in ("strip", "rstrip", "lstrip", "decode")
              and not expr.keywords and all(isinstance(arg, ast.Constant) for arg in expr.args)):
            expr = expr.func.value
        else:
            return expr


def _shared_names(body):
    pending = list(body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            yield from node.names
        elif not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            pending.extend(ast.iter_child_nodes(node))


def _assigned_results(body, launch_call, shared):
    """Associate assertions with proven local assignments in a straight-line block."""
    bound = {}
    for stmt in body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            target = stmt.targets[0].id
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            target = stmt.target.id
        else:
            node = stmt.value if isinstance(stmt, ast.Expr) else stmt
            operands = _assertion_args(node) if bound else ()
            if isinstance(node, ast.Assert) and isinstance(node.test, ast.Compare):
                operands = [node.test.left, *node.test.comparators] if bound else ()
            values = [_result_source(arg) for arg in operands]
            if all(isinstance(val, (ast.Constant, ast.Name)) for val in values):
                for val in values:
                    if isinstance(val, ast.Name) and val.id in bound:
                        yield node, bound[val.id]
                        break
            # Branches, unknown statements and scope changes end the straight-line proof.
            bound.clear()
            continue
        value = _result_source(stmt.value)
        launch = (launch_call(value, assignment=True) if isinstance(value, ast.Call) else
                  bound[value.id][0] if isinstance(value, ast.Name) and value.id in bound else None)
        if launch and target not in shared:
            bound[target] = (launch, {"name": target, "line": stmt.lineno})
        elif isinstance(value, (ast.Constant, ast.Name)):
            bound.pop(target, None)
        else:
            bound.clear()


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

    # Preserve direct invocation evidence while requiring a simple returned
    # value before tracing it through a local assignment.
    helpers = {}
    forwarded = {}
    for name, fn in definitions.items():
        for stmt in fn.body:
            if isinstance(stmt, ast.Return) and stmt.value:
                for call in ast.walk(stmt.value):
                    if isinstance(call, ast.Call) and (launch := _launch(call, names, entries, records)):
                        helpers[name] = launch
                        if (stmt is fn.body[-1] and call is _result_source(stmt.value)
                                and all(isinstance(s, (ast.Pass, ast.Expr, ast.Assign, ast.AnnAssign))
                                        for s in fn.body[:-1])):
                            forwarded[name] = launch
                        break

    def launch_call(call, *, assignment=False):
        launch = _launch(call, names, entries, records)
        lookup = forwarded if assignment else helpers
        return launch or (lookup.get(call.func.id) if isinstance(call.func, ast.Name) else None)

    may_share_names = native and (b"global" in data or b"nonlocal" in data)
    assigned = {}
    found = []
    nodes = ((node, offset) for statement, offset in statements for node in ast.walk(statement))
    for node, offset in nodes:
        if native and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            shared = set(_shared_names(node.body)) if may_share_names else ()
            assigned.update(_assigned_results(node.body, launch_call, shared))
        args = _assertion_args(node)
        if not args:
            continue
        literal = None
        launch, assignment = assigned.pop(node, (None, None))
        for arg in args:
            for child in ast.walk(arg):
                if literal is None and _text(child) in wanted:
                    literal = child
                if launch is None and isinstance(child, ast.Call):
                    launch = launch_call(child)
        if literal is not None or launch:
            row = {"line": node.lineno + offset}
            if literal is not None:
                row["literal"] = literal.value
                if literal.lineno != node.lineno:
                    row["literal_line"] = literal.lineno + offset
            if launch:
                row["launch"] = launch
            if assignment:
                row["assignment"] = assignment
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
