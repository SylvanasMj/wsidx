"""Bounded test selection from Python assertions, CLI invocations and task terms."""

import ast
import io
import re
import tokenize
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from pathlib import Path

from wsidx_core.content_profile import node_type_of
from wsidx_core.filesystem_paths import long_path
from wsidx_core.python_syntax import unique_bindings


_LABEL = re.compile(rb"""(["'])([a-z][a-z0-9]{1,30}(?:-[a-z0-9]{1,30})+)\1""")
_ARG_LITERAL = re.compile(rb"""(?=(["'])([\w./\\\x80-\xff -]+)\1)""")
_TASK_WORD = re.compile(r"\w+")
_TASK_TOKEN_TYPES = {tokenize.NAME, tokenize.STRING, getattr(tokenize, "FSTRING_MIDDLE", -1)}
_TASK_SNIPPET_CAP = 240
_TASK_BODY_BASIS = "task-terms-in-python-test"
_TASK_NAME_BASIS = "task-terms-in-python-test-name"
_MAX_FILES = 64
_MAX_BYTES = 1024 * 1024
_RUNNERS = {"subprocess.run", "subprocess.check_output", "subprocess.check_call", "subprocess.call", "subprocess.Popen"}


def labels(data):
    return {match[2] for match in _LABEL.finditer(data)}


def _module_bindings(tree):
    """Use globally unique bindings only. Shadowed names still get literal-only hints."""
    bindings = unique_bindings(tree)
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


def _task_functions(tree):
    owner = tree if isinstance(tree, ast.ClassDef) else None
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            yield from _task_functions(node)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            yield owner, node


def _task_nodes(function, *, assertions=False):
    body = function.body[1:] if ast.get_docstring(function, clean=False) is not None else function.body
    pending = list(reversed(body))
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if (isinstance(node, (ast.Call, ast.JoinedStr)) or _text(node) is not None
                or (assertions and isinstance(node, ast.Assert))):
            yield node
        pending.extend(reversed(list(ast.iter_child_nodes(node))))


def _task_windows(source, words, term_count):
    """Yield the minimal complete windows in increasing start and end order."""
    counts = Counter()
    first = 0
    previous_left = previous_right = left_byte = right_byte = 0
    for term, _, right in words:
        counts[term] += 1
        if len(counts) != term_count:
            continue
        first_term, left, _ = words[first]
        while counts[first_term] > 1:
            counts[first_term] -= 1
            first += 1
            first_term, left, _ = words[first]
        del counts[first_term]
        first += 1
        if right - left > _TASK_SNIPPET_CAP:
            continue
        # AST columns count UTF-8 bytes. Encode each traversed part of the line once per boundary.
        left_byte += len(source[previous_left:left].encode("utf-8"))
        right_byte += len(source[previous_right:right].encode("utf-8"))
        previous_left, previous_right = left, right
        yield left_byte, right_byte, left, right


def _task_match(function, lines, windows, window_lines):
    index = bisect_left(window_lines, function.lineno)
    if index == len(window_lines) or window_lines[index] > function.end_lineno:
        return None
    match = None
    for node in _task_nodes(function):
        stop = min(node.end_lineno + 1, match[0]) if match else node.end_lineno + 1
        start_index = bisect_left(window_lines, node.lineno)
        stop_index = bisect_left(window_lines, stop)
        for line_index in range(start_index, stop_index):
            line = window_lines[line_index]
            candidates = windows[line]
            start_column = node.col_offset if line == node.lineno else 0
            # A later window also ends later, so only the first viable start can help.
            index = bisect_left(candidates, start_column, key=lambda window: window[0])
            if index == len(candidates):
                continue
            _, end_column, left, right = candidates[index]
            if line == node.end_lineno and end_column > node.end_col_offset:
                continue
            offset = max(0, left - min(40, _TASK_SNIPPET_CAP - (right - left)))
            source = lines[line - 1]
            match = line, source[offset:offset + _TASK_SNIPPET_CAP].strip(), node
            break
    return match


def _context_line(lines, line):
    return {"line": line, "snippet": lines[line - 1].strip()[:_TASK_SNIPPET_CAP]}


def _task_statement_index(body, node):
    return bisect_right(body, (node.lineno, node.col_offset), key=lambda stmt: (stmt.lineno, stmt.col_offset)) - 1


def _following_assertions(body, index, lines):
    """Show adjacent assertions on the result of a simple local assignment."""
    statement = body[index]
    if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
        target = statement.targets[0]
    elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
        target = statement.target
    else:
        return []
    if not isinstance(target, ast.Name):
        return []
    context = []
    end = statement.end_lineno
    for following in body[index + 1:index + 3]:
        if following.lineno != end + 1:
            break
        operands = _assertion_args(following.value if isinstance(following, ast.Expr) else following)
        if not any(isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id == target.id
                   for operand in operands for node in ast.walk(operand)):
            break
        context.append(_context_line(lines, following.lineno))
        end = following.end_lineno
    return context


def _task_context(function, node, lines, line):
    if line < node.end_lineno:
        following = _context_line(lines, line + 1)
        if not following["snippet"].startswith("#") and _TASK_WORD.search(following["snippet"]):
            return [following]
    index = _task_statement_index(function.body, node)
    if index >= 0 and line == function.body[index].end_lineno:
        return _following_assertions(function.body, index, lines)
    return []


def _task_name_context(function, lines):
    first_call = None
    previous = None
    for node in _task_nodes(function, assertions=True):
        if node.lineno == function.lineno:
            continue
        if _assertion_args(node):
            return [_context_line(lines, node.lineno)]
        if not isinstance(node, ast.Call):
            continue
        if first_call is None:
            first_call = node.lineno
        index = _task_statement_index(function.body, node)
        if index >= 0 and index != previous:
            if context := _following_assertions(function.body, index, lines):
                return [_context_line(lines, node.lineno), *context]
            previous = index
    return [_context_line(lines, first_call)] if first_call is not None else []


def _task_evidence(data, terms, *, path=None, detail_limit=None, name_detail_limit=None, case_details=False,
                   case_value=None):
    if not terms:
        return []
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
        source = data.decode(encoding).replace("\r\n", "\n").replace("\r", "\n")
        if any(term not in source for term in terms):
            return []
        tree = ast.parse(source)
        lines = source.split("\n")
        words = defaultdict(list)
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type in _TASK_TOKEN_TYPES:
                for line in range(token.start[0], token.end[0] + 1):
                    start = token.start[1] if line == token.start[0] else 0
                    end = token.end[1] if line == token.end[0] else len(lines[line - 1])
                    for word in _TASK_WORD.finditer(lines[line - 1], start, end):
                        if word[0] in terms:
                            words[line].append((word[0], word.start(), word.end()))
    except (SyntaxError, ValueError, RecursionError, tokenize.TokenError, LookupError):
        return None

    windows = {}
    for line, positions in words.items():
        if spans := list(_task_windows(lines[line - 1], positions, len(terms))):
            windows[line] = spans
    window_lines = sorted(windows)
    name_terms = [(re.compile(rf"(?:^|_){re.escape(term)}(?:_|$)"), term.startswith("test_")) for term in terms]
    matches, name_matches, exact, name_exact = [], [], [], []
    pytest = source_context = None
    for owner, function in _task_functions(tree):
        if match := _task_match(function, lines, windows, window_lines):
            candidates, cap = matches, detail_limit
            line, snippet, node = match
            row = {"line": line, "snippet": snippet, "section": "behavior-task", "basis": _TASK_BODY_BASIS}
        elif all(pattern.search(function.name if includes_prefix else function.name[5:])
                 for pattern, includes_prefix in name_terms):
            candidates, cap = name_matches, name_detail_limit
            row = {**_context_line(lines, function.lineno), "section": "behavior-task-name", "basis": _TASK_NAME_BASIS}
        else:
            continue
        row.update(function=f"{owner.name}.{function.name}" if owner is not None else function.name,
                   function_line=function.lineno)
        if path is not None and pytest is None and (case_value is not None or cap is None or len(candidates) < cap):
            from wsidx_core.pytest_nodes import PytestCandidates
            from wsidx_core.source_context import SourceContext

            pytest = PytestCandidates(tree, path)
            source_context = SourceContext(tree, lines)
        if case_value is not None and pytest is not None:
            from wsidx_core.pytest_cases import lookup_cases

            decorators, names = pytest.parameter_sources(owner, function)
            if decorators:
                row["pytest"] = pytest.for_definition(owner, function)
                if not row["pytest"]["known"]:
                    decorators = []
            lookup = lookup_cases(function, node if match else None, decorators, names, lines, case_value, terms=terms)
            row["case_lookup"] = lookup
            if lookup["known"]:
                candidates = exact if match else name_exact
        if cap is None or len(candidates) < cap:
            context = (_task_context(function, node, lines, line) if match else
                       _task_name_context(function, lines))
            if context:
                row["context"] = context
            if path is not None:
                row.update(source_context.task_clues(owner, function, row["line"], terms))
                if "pytest" not in row:
                    row["pytest"] = pytest.for_definition(owner, function)
                parameterization = pytest.parameterization(owner, function, lines if case_details else None)
                if parameterization:
                    row["parameterization"] = parameterization
        candidates.append(row)
    return exact + name_exact + matches + name_matches


def find_behavior_tests(root, records, contracts, limit, *, entries, named_entry, task=None, case_details=False,
                        case_value=None):
    scope = {"basis": "python-assertions", "files_read": 0, "bytes_read": 0, "known": 0, "linked": 0, "literal_only": 0,
             "scope": "indexed-python-test-paths", "skipped": 0}
    hits = []
    task_hits, task_names, exact, name_exact = [], [], [], []
    task_known = name_known = 0
    terms = set(_TASK_WORD.findall(task or ""))
    if task is not None:
        scope["task"] = {"terms": sorted(terms), "known": 0, "returned": 0, "parse_skipped": 0}
        if case_value is not None:
            lookup = {"value": case_value, "known": 0, "returned": 0, "unresolved": 0, "truncated": False,
                      "state": "unresolved"}
            scope["task"]["case_lookup"] = lookup
    check_assertions = bool(entries and (contracts or named_entry))
    if not (check_assertions or terms):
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
        if terms:
            # Earlier term-only hits cannot use up the detail budget of a later exact match.
            detail_limit = limit - len(task_hits if case_value is None else exact)
            name_detail_limit = limit - len(task_names if case_value is None else name_exact)
            candidates = _task_evidence(data, terms, path=path, detail_limit=detail_limit,
                                        name_detail_limit=name_detail_limit, case_details=case_details,
                                        case_value=case_value)
            if candidates is None:
                scope["task"]["parse_skipped"] += 1
            else:
                for candidate in candidates:
                    result = candidate.get("case_lookup")
                    if result:
                        lookup["known"] += result["known"]
                        lookup["unresolved"] += bool(result["unresolved"])
                        lookup["truncated"] |= result["truncated"]
                    if candidate["basis"] == _TASK_NAME_BASIS:
                        name_known += 1
                        selected = name_exact if result and result["known"] else task_names
                    else:
                        task_known += 1
                        selected = exact if result and result["known"] else task_hits
                    if len(selected) < limit:
                        selected.append({"rec": "row", "verification_state": "candidate", "path": path, **candidate})
        if not check_assertions:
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
    if task is not None:
        task_known += name_known
        task_hits = (exact + name_exact + task_hits + task_names)[:limit]
        if case_value is not None and terms:
            from wsidx_core.pytest_cases import lookup_state

            lookup["returned"] = sum(len(row["case_lookup"]["matches"]) for row in task_hits)
            lookup["truncated"] |= bool(scope["skipped"] or scope["task"]["parse_skipped"]
                                        or lookup["known"] > lookup["returned"])
            lookup["state"] = lookup_state(lookup)
        scope["task"].update(known=task_known, returned=len(task_hits))
        if name_known:
            returned = sum(row["basis"] == _TASK_NAME_BASIS for row in task_hits)
            scope["task"].update(name_known=name_known, name_returned=returned)
        if task_known > len(task_hits):
            scope["task"]["hint"] = "还有候选未显示。可提高 --limit，比较实际输入与断言。"
        elif terms and not task_known:
            scope["task"]["hint"] = (
                "正文要求词出现在同一调用或字符串的同一行，名称候选要求词都落在同一个测试函数名。"
                "可减少关键词，或在测试面板搜索正文。"
            )
    return hits[:limit] + task_hits, scope
