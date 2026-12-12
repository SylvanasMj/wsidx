"""Bounded source evidence for inline pytest parametrization decorators."""

import ast


_BLOCK_LIMIT = 4
_SAMPLE_LIMIT = 4
_COMPLETE_CASE_LIMIT = 12
_COMPLETE_LINE_LIMIT = 12
_COMPLETE_BYTE_LIMIT = 640
_INSPECT_LIMIT = 128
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
