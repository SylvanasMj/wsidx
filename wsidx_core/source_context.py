"""Read Python line ownership and binding clues from source supplied by the caller."""

import ast
import io
import tokenize
from collections import defaultdict
from dataclasses import dataclass

from wsidx_core.pytest_nodes import PytestCandidates
from wsidx_core.python_syntax import binding_name, parse_source


_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_DEFINITIONS = (*_FUNCTIONS, ast.ClassDef)
_EXPRESSION_SCOPES = (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_EXCERPT_LINES = 24
_EXCERPT_CHARS = 4096
_CLUE_LIMIT = 4
_SNIPPET_LIMIT = 240


def _start_line(node):
    decorators = getattr(node, "decorator_list", ())
    return decorators[0].lineno if decorators else getattr(node, "lineno", 0)


def _contains(node, line):
    return _start_line(node) <= line <= (getattr(node, "end_lineno", None) or 0)


def _owner_row(node):
    return {"name": node.name, "line": node.lineno, "start_line": _start_line(node), "end_line": node.end_lineno}


def _owners(scopes):
    """Nearest enclosing class and function from outermost to innermost scopes."""
    result = {}
    for scope in scopes:
        if isinstance(scope, _DEFINITIONS):
            result["class" if isinstance(scope, ast.ClassDef) else "function"] = _owner_row(scope)
    return result


def _enclosing_scopes(tree, line):
    scopes = [tree]
    pending = list(reversed(tree.body))
    while pending:
        node = pending.pop()
        if not _contains(node, line):
            continue
        if isinstance(node, _DEFINITIONS):
            scopes.append(node)
            pending = list(reversed(node.body))
        else:
            pending.extend(reversed(list(ast.iter_child_nodes(node))))
    return scopes


@dataclass
class _Binding:
    node: ast.AST
    kind: str
    direct: bool
    origin: str | None = None
    value: ast.AST | None = None
    imported: str | None = None


def _scope_bindings(scope):
    """List names in one lexical scope without treating nested bodies as its own."""
    bindings = defaultdict(list)
    direct = set(scope.body)
    if isinstance(scope, _FUNCTIONS):
        for arg in ast.iter_child_nodes(scope.args):
            if isinstance(arg, ast.arg):
                bindings[arg.arg].append(_Binding(arg, "parameter", True))
    for param in getattr(scope, "type_params", ()):
        bindings[param.name].append(_Binding(param, "type-parameter", True))

    pending = [(node, None) for node in reversed(scope.body)]
    while pending:
        node, parent = pending.pop()
        if isinstance(node, _DEFINITIONS):
            kind = "module-definition" if isinstance(scope, ast.Module) else "local-definition"
            bindings[node.name].append(_Binding(node, kind, node in direct))
            # Decorators, bases and defaults are evaluated outside the definition's body.
            headers = (value for key, value in ast.iter_fields(node) if key != "body")
            for header in headers:
                for child in header if isinstance(header, list) else (header,):
                    if isinstance(child, ast.AST):
                        _record_named_expressions(child, bindings)
            continue
        if isinstance(node, _EXPRESSION_SCOPES):
            _record_named_expressions(node, bindings)
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            base = "." * node.level + (node.module or "") if isinstance(node, ast.ImportFrom) else ""
            sep = "." if base and not base.endswith(".") else ""
            for alias in node.names:
                name = alias.asname or alias.name.partition(".")[0]
                imported = base + sep + alias.name
                # "import a.b" binds a. Both "import a.b as c" and "from a import b" bind a.b.
                origin = name if isinstance(node, ast.Import) and not alias.asname else imported
                bindings[name].append(_Binding(node, "import", node in direct, origin, imported=imported))
            continue
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            for name in node.names:
                bindings[name].append(_Binding(node, "declaration", False))
        elif name := binding_name(node):
            value = None
            kind = "write"
            if parent in direct and isinstance(node, ast.Name):
                if isinstance(parent, ast.Assign) and parent.targets == [node]:
                    value = parent.value
                elif isinstance(parent, ast.AnnAssign) and parent.target is node:
                    value = parent.value
                if value is not None:
                    kind = "assignment"
            bindings[name].append(_Binding(parent if value is not None else node, kind, value is not None, value=value))
        pending.extend((child, node) for child in reversed(list(ast.iter_child_nodes(node))))
    return bindings


def _record_named_expressions(node, bindings):
    # A comprehension may write into its enclosing scope. Keep this conservative
    # when a header or comprehension contains further nested expression scopes.
    for child in ast.walk(node):
        if isinstance(child, ast.NamedExpr):
            bindings[child.target.id].append(_Binding(child, "write", False))


def _reference(node):
    parts = []
    while isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
        return node, ".".join((node.id, *reversed(parts)))
    return None


def _uses_on_line(body, line):
    pending = list(reversed(body))
    while pending:
        node = pending.pop()
        if isinstance(node, (*_DEFINITIONS, *_EXPRESSION_SCOPES)) or not _contains(node, line):
            continue
        if isinstance(node, ast.Call) and (ref := _reference(node.func)):
            yield True, *ref
            pending.extend(reversed([*node.args, *node.keywords]))
        elif ref := _reference(node):
            yield False, *ref
        else:
            pending.extend(reversed(list(ast.iter_child_nodes(node))))


class SourceContext:
    """Reuse a parsed tree and lines across the results for one source file."""

    def __init__(self, tree, lines):
        self.tree = tree
        self.lines = lines
        self.scoped_bindings = {}

    def _snippet(self, line):
        return self.lines[line - 1].strip()[:_SNIPPET_LIMIT]

    def _binding_row(self, name, site, binding):
        line = binding.node.lineno
        row = {"name": name, "use_line": site.lineno, "kind": binding.kind, "line": line,
               "snippet": self._snippet(line)}
        if binding.origin is not None:
            row["origin"] = binding.origin
            if binding.imported != binding.origin:
                row["imported"] = binding.imported
        return row

    def _argument_clues(self, scopes, call):
        """Only immediate name bindings. Following argument calls would branch the lookup."""
        slots = []
        for index, arg in enumerate(call.args[:_CLUE_LIMIT]):
            if isinstance(arg, ast.Starred):
                break  # Subsequent positions depend on the unpacked iterable.
            slots.append(({"position": index}, arg))
        slots.extend(({"keyword": kw.arg}, kw.value) for kw in call.keywords[:_CLUE_LIMIT] if kw.arg)
        clues = []
        for slot, arg in slots:
            if (ref := _reference(arg)) and (binding := self._resolve(scopes, *ref, depth=_CLUE_LIMIT)):
                slot.update((key, binding[key]) for key in ("name", "kind", "line", "origin", "imported", "known")
                            if key in binding)
                clues.append(slot)
                if len(clues) == _CLUE_LIMIT:
                    break
        return clues

    def _resolve(self, scopes, site, name, depth=0):
        for index in range(len(scopes) - 1, -1, -1):
            scope = scopes[index]
            if index < len(scopes) - 1 and isinstance(scope, ast.ClassDef):
                if any(param.name == site.id for param in getattr(scope, "type_params", ())):
                    return None
                continue  # Methods don't look up bare names in the class dictionary.
            if scope not in self.scoped_bindings:
                self.scoped_bindings[scope] = _scope_bindings(scope)
            bindings = self.scoped_bindings[scope]
            candidates = bindings.get(site.id, []) + bindings.get("*", [])
            if not candidates:
                continue
            binding = candidates[0]
            end = (binding.node.end_lineno, binding.node.end_col_offset)
            if (len(candidates) != 1 or not binding.direct
                    or binding.origin and binding.origin.endswith("*")
                    or binding.kind not in ("parameter", "type-parameter") and end > (site.lineno, site.col_offset)):
                return {"name": name, "use_line": site.lineno, "kind": "ambiguous", "known": len(candidates),
                        "candidates": [self._binding_row(name, site, candidate) for candidate in candidates[:_CLUE_LIMIT]]}
            row = self._binding_row(name, site, binding)
            if depth < _CLUE_LIMIT and binding.value is not None:
                value = binding.value
                call = isinstance(value, ast.Call)
                if ref := _reference(value.func if call else value):
                    enclosing = scopes[:index + 1]
                    if origin := self._resolve(enclosing, *ref, depth + 1):
                        row["kind"] = "call-result" if call else "alias"
                        if call and origin["kind"] != "ambiguous":
                            callee = origin["via"][-1] if "via" in origin else origin
                            callee["role"] = "callee"
                            if arguments := self._argument_clues(enclosing, value):
                                row["arguments"] = arguments
                        origin.setdefault("via", []).append(row)
                        return origin
            return row
        return None

    def bindings(self, scopes, line, terms=()):
        # A string literal in an unrelated call must not imply a binding for
        # the searched term. Explicit line reads can still inspect all uses.
        uses = [use for use in _uses_on_line(scopes[-1].body, line)
                if not terms or terms.intersection(use[2].split("."))]
        uses.sort(key=lambda use: (use[1].lineno != line, not use[0]))
        rows, seen = [], set()
        for called, site, name in uses:
            key = name, site.lineno
            if key in seen:
                continue
            seen.add(key)
            if row := self._resolve(scopes, site, name):
                if called and "via" not in row and row["kind"] != "ambiguous":
                    row["role"] = "callee"
                rows.append(row)
            if len(rows) == _CLUE_LIMIT:
                break
        return rows

    def task_clues(self, owner, function, line, terms):
        scopes = [self.tree, function] if owner is None else [self.tree, owner, function]
        result = {"owner": _owners(scopes)}
        if bindings := self.bindings(scopes, line, terms):
            result["bindings"] = bindings
        return result


def _excerpt(lines, line, end_line, line_count):
    excerpt = []
    remaining = _EXCERPT_CHARS
    available_end = min(end_line, line_count)
    for number in range(line, min(available_end + 1, line + _EXCERPT_LINES)):
        text = lines[number - 1]
        if excerpt:
            remaining -= 1  # Account for the newline between displayed lines.
            if len(text) > remaining:
                break
        row = {"line": number, "text": text[:remaining]}
        excerpt.append(row)
        if len(text) > remaining:
            row["truncated"] = True
            break
        remaining -= len(text)

    excerpt_end_line = excerpt[-1]["line"]
    more = excerpt_end_line < available_end
    result = {"end_line": end_line, "line_count": line_count, "excerpt": excerpt,
              "excerpt_end_line": excerpt_end_line, "truncated": more or bool(excerpt[0].get("truncated"))}
    if more:
        result["next_line"] = excerpt_end_line + 1
    if end_line > line_count:
        result["eof"] = True
    return result


def describe(data: bytes, path: str, line: int, end_line: int | None = None) -> dict:
    """Describe a 1-based Python source line and optionally show a bounded excerpt."""
    result = {"state": "ok", "line": line, "verification_state": "unverified"}
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
        source = data.decode(encoding).replace("\r\n", "\n").replace("\r", "\n")
    except (SyntaxError, UnicodeError, LookupError):
        return {**result, "state": "decode-error"}
    lines = source.split("\n")
    line_count = len(lines) - (not source or source.endswith("\n"))
    if type(line) is not int or not 1 <= line <= line_count:
        return {**result, "state": "line-out-of-range", "line_count": line_count}
    text = lines[line - 1]
    result["text"] = text[:_EXCERPT_CHARS]
    if len(text) > _EXCERPT_CHARS:
        result["text_truncated"] = True
        result["truncated"] = True
    if end_line is not None:
        if type(end_line) is not int or end_line < line:
            return {**result, "state": "invalid-range", "end_line": end_line}
        result.update(_excerpt(lines, line, end_line, line_count))
    tree, error = parse_source(source, path)
    if error:
        return {**result, "state": "syntax-error", "error": error}

    scopes = _enclosing_scopes(tree, line)
    result["owner"] = _owners(scopes)
    result["bindings"] = SourceContext(tree, lines).bindings(scopes, line)
    owner = None
    for function in scopes[1:]:
        if isinstance(function, ast.ClassDef):
            owner = function
            continue
        if function.name.startswith("test_"):
            result["pytest"] = PytestCandidates(tree, path.replace("\\", "/")).for_definition(owner, function)
        break  # Local helpers belong to the enclosing test, never their own pytest node.
    return result
