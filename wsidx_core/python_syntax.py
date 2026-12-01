"""Shared syntax observations. Each consumer chooses its own scope and evidence rules."""

import ast


def binding_name(node):
    """Name introduced, invalidated or directly mutated by this node."""
    if isinstance(node, (ast.Name, ast.Attribute)):
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            if isinstance(node, ast.Name):
                return node.id
            if isinstance(node.value, ast.Name):
                return node.value.id
    elif isinstance(node, ast.alias):
        return node.asname or node.name.partition(".")[0]
    elif isinstance(node, ast.arg):
        return node.arg
    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                           ast.ExceptHandler, ast.MatchAs, ast.MatchStar)):
        return node.name
    elif isinstance(node, ast.MatchMapping):
        return node.rest
    return None


def unique_bindings(tree):
    """Single, unshadowed bindings for analyses restricted to module-level names."""
    bindings = {}
    for node in ast.walk(tree):
        name = binding_name(node)
        if name == "*":
            return {}
        if name is not None:
            bindings[name] = None if name in bindings else node
    return bindings


def parse_source(text, path):
    try:
        return ast.parse(text, filename=path), None
    except (SyntaxError, ValueError, RecursionError) as exc:
        return None, {"line": getattr(exc, "lineno", None), "kind": type(exc).__name__}
