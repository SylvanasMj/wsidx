"""Bounded source evidence for inline pytest parametrization decorators."""

import ast


_BLOCK_LIMIT = 4
_SAMPLE_LIMIT = 4
_COMPLETE_CASE_LIMIT = 12
_COMPLETE_LINE_LIMIT = 12
_COMPLETE_BYTE_LIMIT = 640
_INSPECT_LIMIT = 128
_LOOKUP_LIMIT = 1024
_PARAMETER_LIMIT = 16
_SNIPPET_LIMIT = 240
_SNIPPET_LINES = 6


def _arguments(call):
    positional = call.args[:2]
    if any(isinstance(arg, ast.Starred) for arg in positional) or any(kw.arg is None for kw in call.keywords):
        return None, None
    keywords = {kw.arg: kw.value for kw in call.keywords}
    names = positional[0] if positional else keywords.get("argnames")
    values = positional[1] if len(positional) == 2 else keywords.get("argvalues")
    if (positional and "argnames" in keywords) or (len(positional) == 2 and "argvalues" in keywords):
        return None, None
    return names, values


def _parameter_names(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        names = [name for part in node.value.split(",") if (name := part.strip())]
    elif isinstance(node, (ast.List, ast.Tuple)):
        if not all(isinstance(item, ast.Constant) and isinstance(item.value, str) for item in node.elts):
            return []
        names = [item.value for item in node.elts]
    else:
        return []
    return names if names and len(names) == len(set(names)) and all(name.isidentifier() for name in names) else []


def _cell_key(cell):
    if isinstance(cell, ast.Constant):
        return type(cell.value), cell.value
    if isinstance(cell, (ast.Tuple, ast.List)) and len(cell.elts) <= 16:
        if all(isinstance(item, ast.Constant) for item in cell.elts):
            return type(cell), tuple((type(item.value), item.value) for item in cell.elts)
    return None


def _case_cells(row, argnames, parameter_count, pytest_names):
    if (isinstance(row, ast.Call) and isinstance(row.func, ast.Attribute) and row.func.attr == "param"
            and isinstance(row.func.value, ast.Name) and row.func.value.id in pytest_names):
        cells = row.args
    elif isinstance(row, (ast.Tuple, ast.List)) and not (
            parameter_count == 1 and isinstance(argnames, ast.Constant)):
        cells = row.elts
    else:
        cells = (row,)
    return cells if len(cells) == parameter_count else ()


def _contrast_pairs(rows, argnames, parameter_count, pytest_names):
    """Prefer neighboring cases that differ only in one field's surrounding whitespace."""
    if not 0 < parameter_count <= _PARAMETER_LIMIT:
        return []
    groups = {}
    for row in reversed(rows):
        cells = _case_cells(row, argnames, parameter_count, pytest_names)
        keys = tuple(_cell_key(cell) for cell in cells)
        if not keys or None in keys:
            continue
        for column, (kind, value) in enumerate(keys):
            if kind is not str:
                continue
            stripped = value.strip()
            key = keys[:column] + ((str, stripped),) + keys[column + 1:]
            group = groups.setdefault((column, key), {})
            group.setdefault(stripped != value, row)
    pairs = [tuple(group.values()) for group in groups.values() if len(group) == 2]
    return sorted(pairs, key=lambda pair: (abs(pair[0].lineno - pair[1].lineno), -pair[0].lineno))


def _samples(rows, argnames, parameter_count, pytest_names):
    selected = set()
    for pair in _contrast_pairs(rows, argnames, parameter_count, pytest_names):
        if len(selected.union(pair)) <= _SAMPLE_LIMIT:
            selected.update(pair)
        if len(selected) == _SAMPLE_LIMIT:
            break
    for row in (rows[0], rows[-1], rows[len(rows) // 2], *rows):
        if len(selected) == _SAMPLE_LIMIT:
            break
        selected.add(row)
    return sorted(selected, key=lambda row: (row.lineno, row.col_offset))


def _source_case(node, lines):
    chunks = []
    for number in range(node.lineno, min(node.end_lineno + 1, node.lineno + _SNIPPET_LINES)):
        start = node.col_offset if number == node.lineno else 0
        end = node.end_col_offset if number == node.end_lineno else None
        line = lines[number - 1]
        # AST offsets count UTF-8 bytes, while snippets use the already decoded source.
        chunks.append(line.encode("utf-8")[start:end].decode("utf-8"))
        if sum(map(len, chunks)) >= _SNIPPET_LIMIT:
            break
    source = "\n".join(chunks)
    result = {"line": node.lineno, "end_line": node.end_lineno, "snippet": source[:_SNIPPET_LIMIT]}
    if len(source) > _SNIPPET_LIMIT or number < node.end_lineno:
        result["truncated"] = True
    return result


def _short_table(block, lines):
    if block["state"] != "static" or block["case_count"] > _COMPLETE_CASE_LIMIT:
        return False
    start, end = block["start_line"], block["end_line"]
    if end - start >= _COMPLETE_LINE_LIMIT:
        return False
    table_lines = lines[start - 1:end]
    if sum(map(len, table_lines)) + end - start > _COMPLETE_BYTE_LIMIT:
        return False
    return len("\n".join(table_lines).encode("utf-8")) <= _COMPLETE_BYTE_LIMIT


def _block(call, lines, pytest_names):
    argnames, values = _arguments(call)
    names = _parameter_names(argnames)
    span = [node for node in (argnames, values) if node is not None]
    block = {"start_line": min((node.lineno for node in span), default=call.lineno),
             "end_line": max((node.end_lineno for node in span), default=call.end_lineno),
             "case_count": None, "state": "unresolved", "reason": "argvalues-expression"}
    if isinstance(values, (ast.List, ast.Tuple)):
        if any(isinstance(row, ast.Starred) for row in values.elts):
            block.update(state="partial", reason="unpacking")
        else:
            block["case_count"] = len(values.elts)
            if names:
                block["state"] = "static"
                del block["reason"]
            else:
                block.update(state="partial", reason="argnames-expression")
    elif argnames is None and values is None:
        block["reason"] = "arguments-unresolved"
    if lines is not None:
        rows = values.elts if isinstance(values, (ast.List, ast.Tuple)) else ()
        if len(rows) > _INSPECT_LIMIT:
            half = _INSPECT_LIMIT // 2
            rows = [*rows[:half], *rows[-half:]]
        rows = [row for row in rows if not isinstance(row, ast.Starred)]
        if len(rows) > _SAMPLE_LIMIT and not _short_table(block, lines):
            rows = _samples(rows, argnames, len(names), pytest_names)
        cases = [_source_case(row, lines) for row in rows]
        parameters_truncated = len(names) > _PARAMETER_LIMIT
        block.update(parameters=names[:_PARAMETER_LIMIT], cases=cases,
                     truncated=(parameters_truncated or block["case_count"] != len(cases)
                                or any(case.get("truncated") for case in cases)))
        if parameters_truncated:
            block["parameters_truncated"] = True
    return block


def describe_parameterization(decorators, lines, pytest_names):
    blocks = [_block(call, lines, pytest_names) for call in decorators[:_BLOCK_LIMIT]]
    if len(decorators) > _BLOCK_LIMIT:
        blocks[-1]["more_blocks"] = len(decorators) - _BLOCK_LIMIT
    return blocks


def lookup_state(result):
    if result["known"]:
        return "matched"
    if result["truncated"]:
        return "truncated"
    return "unresolved" if result["unresolved"] else "not-found"


def _rebound_names(expr):
    return {node.target.id for node in ast.walk(expr) if isinstance(node, ast.NamedExpr)}


def _operands(expr, assigned=None):
    """Orient a simple equality around its call or previously assigned result."""
    if not isinstance(expr, ast.Compare):
        return expr, None
    if len(expr.ops) != 1 or not isinstance(expr.ops[0], ast.Eq):
        return None, None
    left, right = expr.left, expr.comparators[0]
    if isinstance(right, ast.Call) and isinstance(left, ast.Call):
        return None, None
    if isinstance(right, ast.Call) or (isinstance(right, ast.Name) and right.id == assigned):
        return right, left
    return left, right


def _paired_inputs(body, task_node, terms):
    """Two plain equalities may reuse a previous expectation as a later input."""
    if (not isinstance(task_node, ast.Call) or not isinstance(task_node.func, ast.Name)
            or terms != {task_node.func.id}):
        return None
    inputs = {}
    for assertion in body:
        call, other = _operands(assertion.test)
        if (not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name)
                or call.func.id != task_node.func.id or not isinstance(other, (ast.Name, ast.Constant))
                or any(kw.arg is None for kw in call.keywords)):
            return None
        expected = other.id if isinstance(other, ast.Name) else None
        for arg in (*call.args, *(kw.value for kw in call.keywords)):
            if isinstance(arg, ast.Name):
                inputs.setdefault(arg.id, (expected, assertion.lineno))
            elif not isinstance(arg, ast.Constant):
                return None
    return inputs, {task_node.func.id}, None


def _case_roles(function, task_node, terms):
    """Track direct inputs, unevaluated uses and expectations independently."""
    body = function.body[1:] if ast.get_docstring(function, clean=False) is not None else function.body
    if len(body) not in (1, 2) or not isinstance(body[-1], ast.Assert):
        return None
    assertion = body[-1]
    assigned = None
    if len(body) == 2:
        first = body[0]
        if isinstance(first, ast.Assert):
            return _paired_inputs(body, task_node, terms)
        if isinstance(first, ast.Assign) and len(first.targets) == 1:
            target = first.targets[0]
        elif isinstance(first, ast.AnnAssign):
            target = first.target
        else:
            return None
        if not isinstance(target, ast.Name):
            return None
        assigned = target.id
    expr, other = _operands(assertion.test, assigned)
    expected = other.id if isinstance(other, ast.Name) else None
    if assigned:
        if not isinstance(expr, ast.Name) or expr.id != assigned or expected == expr.id:
            return None
        expr = first.value
    if not isinstance(expr, ast.Call) or (task_node is not None and task_node is not expr):
        return None
    # Keep the wrapper on **kwargs, just as *args retains its ast.Starred node.
    arguments = [*expr.args, *(kw.value if kw.arg is not None else kw for kw in expr.keywords)]
    # A receiver can itself be a table value (want.strip() == want).
    inputs = set()
    expressions = {node.id for node in ast.walk(expr.func) if isinstance(node, ast.Name)}
    for arg in arguments:
        if isinstance(arg, ast.Name):
            inputs.add(arg.id)
        else:
            expressions.update(node.id for node in ast.walk(arg)
                               if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load))
    # An assignment expression can change the value before the call or
    # comparison. Do not attach the original cell as evidence for that name.
    rebound = _rebound_names(expr)
    # Only a call on the right runs after the left operand. An assigned
    # result on the right refers to a call that ran before the assertion.
    if isinstance(assertion.test, ast.Compare) and assertion.test.comparators[0] is expr:
        rebound.update(inputs & _rebound_names(assertion.test.left))
    if expected in rebound:
        expected = None
    return dict.fromkeys(inputs - rebound, (expected, assertion.lineno)), expressions | rebound, expected


def _named_case(row, lines, fields, name, expected, assertion_line):
    result = {**_source_case(row, lines), "input": {"name": name, "value": fields[name].value},
              "assertion_line": assertion_line}
    cell = fields.get(expected)
    if isinstance(cell, ast.Constant):
        literal = cell.value
        if (literal is None or isinstance(literal, int) and literal.bit_length() <= 63
                or isinstance(literal, str) and len(literal) <= _SNIPPET_LIMIT):
            result["expected"] = {"name": expected, "value": literal}
    return result


def lookup_cases(function, task_node, decorators, pytest_names, lines, value, *, terms=None):
    """Search literal inputs independently of the samples selected for --cases."""
    result = {"known": 0, "matches": [], "unresolved": 0, "truncated": len(decorators) > _BLOCK_LIMIT}
    roles = _case_roles(function, task_node, terms) if decorators else None
    if not decorators and any(isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute)
                              and d.func.attr == "parametrize" for d in function.decorator_list):
        result.update(unresolved=1, reason="unresolved-decorator")
    parameters = {arg.arg for arg in (*function.args.args, *function.args.kwonlyargs)}
    seen = set()
    for call in decorators[:_BLOCK_LIMIT]:
        argnames, values = _arguments(call)
        names = _parameter_names(argnames)
        indirect = call.args[2] if len(call.args) > 2 else next(
            (kw.value for kw in call.keywords if kw.arg == "indirect"), None)
        if not roles or not names or not parameters.issuperset(names):
            result.update(unresolved=1, reason="unresolved-roles")
            continue
        if len(names) > _PARAMETER_LIMIT:
            result["truncated"] = True
            continue
        if seen.intersection(names):
            result.update(known=0, matches=[], unresolved=1, reason="duplicate-parameters")
            break
        seen.update(names)
        if indirect is not None and not (isinstance(indirect, ast.Constant) and indirect.value is False):
            result.update(unresolved=1, reason="indirect-parameters")
            continue
        inputs, expressions, expected = roles
        columns = [name for name in names if name in inputs]
        # Only names in this table matter. A direct hit remains evidence even
        # when the same or another column is also transformed or unpacked.
        uncertain = expressions.intersection(names)
        if uncertain:
            result.update(unresolved=1, reason="input-expression")
        if not columns:
            if not uncertain and names != [expected]:
                result.update(unresolved=1, reason="unresolved-roles")
            continue
        if not isinstance(values, (ast.List, ast.Tuple)):
            result.update(unresolved=1, reason="argvalues-expression")
            continue
        result["truncated"] |= len(values.elts) > _LOOKUP_LIMIT
        for row in values.elts[:_LOOKUP_LIMIT]:
            cells = _case_cells(row, argnames, len(names), pytest_names)
            if (not cells or any(isinstance(cell, ast.Starred) for cell in cells)
                    or isinstance(row, ast.Call) and any(kw.arg is None for kw in row.keywords)
                    or not isinstance(argnames, ast.Constant) and isinstance(row, ast.Constant)):
                result.update(unresolved=1, reason="unresolved-row")
                continue
            fields = dict(zip(names, cells))
            if any(not isinstance(fields[name], ast.Constant) for name in columns):
                result.update(unresolved=1, reason="input-expression")
            column = next((name for name in columns if isinstance(fields[name], ast.Constant)
                           and fields[name].value == value), None)
            if column is None:
                continue
            result["known"] += 1
            if len(result["matches"]) < _SAMPLE_LIMIT:
                case = _named_case(row, lines, fields, column, *inputs[column])
                result["matches"].append(case)
                result["truncated"] |= bool(case.get("truncated"))
            else:
                result["truncated"] = True
    result["state"] = lookup_state(result)
    return result
