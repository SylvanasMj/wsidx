"""Store local Python call shapes and check them against changed declarations."""

import ast
from collections import defaultdict
from functools import lru_cache
from inspect import Parameter, Signature

from wsidx_core.python_syntax import parse_source, unique_bindings


def _parameters(arguments):
    leading = arguments.posonlyargs + arguments.args
    required = len(leading) - len(arguments.defaults)
    params = [(argument.arg, "POSITIONAL_ONLY" if index < len(arguments.posonlyargs)
               else "POSITIONAL_OR_KEYWORD", index < required)
              for index, argument in enumerate(leading)]
    if arguments.vararg:
        params.append((arguments.vararg.arg, "VAR_POSITIONAL", True))
    params.extend((argument.arg, "KEYWORD_ONLY", default is None)
                  for argument, default in zip(arguments.kwonlyargs, arguments.kw_defaults))
    if arguments.kwarg:
        params.append((arguments.kwarg.arg, "VAR_KEYWORD", True))
    return [list(parameter) for parameter in params]


def _target(imports, line, spelling):
    candidates = {path for form, _, _, literal, paths in imports.get(line, ())
                  if form == "python-import" and literal == spelling for path in paths}
    if len(candidates) == 1:
        return next(iter(candidates))
    return None


def observe(text, relative, imports, *, parsed=None):
    tree, _ = parsed if parsed is not None else parse_source(text, relative)
    if tree is None or not (bindings := unique_bindings(tree)):
        return {"functions": {}, "calls": []}
    functions = {}
    aliases = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if bindings.get(node.name) is node and not node.decorator_list:
                functions[node.name] = _parameters(node.args)
        elif isinstance(node, ast.ImportFrom) and node.module:
            target = _target(imports, node.lineno, "." * node.level + node.module)
            for alias in node.names:
                name = alias.asname or alias.name
                if target and bindings.get(name) is alias:
                    aliases[name] = (target, alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.asname or alias.name
                target = _target(imports, alias.lineno, alias.name)
                if target and bindings.get(name) is alias and (alias.asname or "." not in name):
                    aliases[name] = (target, None)

    calls = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id in aliases:
            target, member = aliases[func.id]
        elif (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
              and func.value.id in aliases and aliases[func.value.id][1] is None):
            target, _ = aliases[func.value.id]
            member = func.attr
        else:
            continue
        if member is not None:
            calls.append({"target": target, "function": member, "line": node.lineno,
                          "positional": len(node.args), "keywords": [item.arg for item in node.keywords],
                          "expanded": (any(isinstance(arg, ast.Starred) for arg in node.args)
                                       or any(item.arg is None for item in node.keywords))})
    return {"functions": functions, "calls": calls}


def _binding_error(shape, positional, keywords):
    params = [Parameter(name, getattr(Parameter, kind),
                        default=Parameter.empty if required else None)
              for name, kind, required in shape]
    try:
        Signature(params).bind(*([None] * positional), **dict.fromkeys(keywords))
    except TypeError as exc:
        return str(exc)
    return None


def assessments(changed, before, after, old_edges, new_edges):
    """Follow direct evidence. A caller's actual edit starts its own check."""
    binding = lru_cache(maxsize=256)(_binding_error)

    def check_binding(shape, call):
        # Published records contain lists; current observations can also contain tuples.
        return binding(tuple(map(tuple, shape)), call["positional"], tuple(call["keywords"]))

    incoming = defaultdict(dict)
    for edges in (old_edges, new_edges):
        for row in edges:
            if row["to"] in changed and row["from"] in after:
                incoming[row["to"]][row["from"]] = row

    results = []
    for target, sources in sorted(incoming.items()):
        old_functions = before.get(target, {}).get("functions", {})
        new_functions = after.get(target, {}).get("functions", {})
        for source, edge in sorted(sources.items()):
            calls = [call for call in after[source].get("calls", ()) if call["target"] == target]
            if not calls:
                results.append({"path": source, "depends_on": target, "line": edge["line"],
                                "state": "review", "evidence": edge["form"]})
                continue
            for call in calls:
                member = call["function"]
                old_shape, new_shape = old_functions.get(member), new_functions.get(member)
                row = {"path": source, "depends_on": target, "line": call["line"],
                       "function": member, "evidence": "python-static-call-shape"}
                if old_shape is None or new_shape is None or call["expanded"]:
                    row.update(state="review", reason="call-shape-unknown")
                elif (error := check_binding(new_shape, call)) is None:
                    row.update(state="compatible", reason="parameters-bind", behavior="unverified")
                elif check_binding(old_shape, call) is None:
                    row.update(state="needs-change", reason=error)
                else:
                    row.update(state="review", reason="call-already-incompatible")
                results.append(row)
    return results
