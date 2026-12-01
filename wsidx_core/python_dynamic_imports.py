"""Identify statically supported, literal importlib calls in a parsed Python file."""

import ast
from collections import defaultdict
from importlib.util import resolve_name

from wsidx_core.python_syntax import binding_name


def _import_kind(node, alias):
    if isinstance(node, ast.Import):
        if alias.name == "unittest.mock":
            return "unittest.mock" if alias.asname else "unittest"
        if alias.name in ("importlib", "unittest"):
            return alias.name
    elif not node.level:
        qualified = f"{node.module}.{alias.name}"
        if qualified in ("importlib.import_module", "unittest.mock", "unittest.mock.patch"):
            return qualified
    return None


def _mock_context(expr):
    """Return the patch factory binding and, for patch.object, the module variable to check."""
    if not isinstance(expr, ast.Call):
        return None
    factory = expr.func
    target_name = None
    if isinstance(factory, ast.Attribute) and factory.attr == "object":
        target = _argument(expr, "target", 0)
        attribute = _literal_argument(expr, "attribute", 1)
        if not isinstance(target, ast.Name) or not attribute or attribute.value != "import_module":
            return None
        target_name, factory = target.id, factory.value
    else:
        target = _literal_argument(expr, "target", 0)
        if not target or target.value != "importlib.import_module":
            return None
    match factory:
        case ast.Name(id=base):
            return base, "unittest.mock.patch", target_name
        case ast.Attribute(value=ast.Name(id=base), attr="patch"):
            return base, "unittest.mock", target_name
        case ast.Attribute(value=ast.Attribute(value=ast.Name(id=base), attr="mock"), attr="patch"):
            return base, "unittest", target_name
    return None


_TRY_NODES = (ast.Try, getattr(ast, "TryStar", ast.Try))
_LOOP_NODES = (ast.For, ast.AsyncFor, ast.While)


def _branch_bodies(node):
    if isinstance(node, ast.If) or isinstance(node, _LOOP_NODES):
        return node.body, node.orelse
    if isinstance(node, (ast.With, ast.AsyncWith, ast.match_case)):
        return (node.body,)
    if isinstance(node, ast.Match):
        return (node.cases,)
    if isinstance(node, _TRY_NODES):
        return (node.body, *(handler.body for handler in node.handlers), node.orelse, node.finalbody)
    return ()


def literal_import_calls(tree, *, recognize_mock):
    """Prove importlib bindings at the call site, with stable outer names for deferred code."""
    parents = {tree: None}
    bindings = defaultdict(dict)
    writes = defaultdict(dict)
    early_writes = defaultdict(set)
    calls = defaultdict(list)
    patches = defaultdict(list)
    generators = set()
    generator_functions = set()
    guarded = set()
    escaping = []
    externally_written = defaultdict(set)
    stack = [(stmt, tree, stmt) for stmt in tree.body]

    def bind(name, kind=None):
        stable = None if statement in guarded else kind
        previous = bindings[scope].get(name, stable)
        bindings[scope][name] = stable if previous == stable else None
        writes[statement][name] = kind
        # Simple assignment evaluates its RHS before rebinding a direct target.
        if not ((isinstance(statement, ast.Assign) and node in statement.targets)
                or (isinstance(statement, ast.AnnAssign) and node is statement.target)):
            early_writes[statement].add(name)

    def record_patches(owner, expressions):
        contexts = {context for expr in expressions if (context := _mock_context(expr))}
        if contexts:
            patches[statement].append((owner, contexts))

    while stack:
        node, scope, statement = stack.pop()
        if node is statement:
            for body in _branch_bodies(node):
                guarded.update(body)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            if hasattr(node, "name"):
                bind(node.name)
            parents[node] = parents[scope] if isinstance(scope, ast.ClassDef) else scope
            body = node.body if isinstance(node.body, list) else (node.body,)
            stack.extend((child, node, child) for child in body)
            # Decorators, defaults and base classes run in the surrounding scope.
            stack.extend((child, scope, statement) for child in getattr(node, "decorator_list", ()))
            if recognize_mock and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.decorator_list:
                record_patches(node, node.decorator_list)
            if isinstance(node, ast.ClassDef):
                stack.extend((child, scope, statement) for child in (*node.bases, *node.keywords))
            else:
                args = node.args
                for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg):
                    if arg is not None:
                        bindings[node][arg.arg] = None
                stack.extend((value, scope, statement) for value in (*args.defaults, *args.kw_defaults)
                             if value is not None)
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                # Imports in an unmodeled compound statement have unknown reachability.
                bind(binding_name(alias), _import_kind(node, alias) if node is statement else None)
            continue
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            escaping.append((scope, node))
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                calls[statement].append((node, func.id, "importlib.import_module"))
            elif (isinstance(func, ast.Attribute) and func.attr == "import_module"
                  and isinstance(func.value, ast.Name)):
                calls[statement].append((node, func.value.id, "importlib"))
        elif isinstance(node, ast.GeneratorExp):
            generators.add(statement)  # Its body may run after later statements.
        elif isinstance(node, (ast.Yield, ast.YieldFrom)):
            generator_functions.add(scope)
        elif recognize_mock and isinstance(node, (ast.With, ast.AsyncWith)):
            record_patches(node, (item.context_expr for item in node.items))
        elif not isinstance(node, ast.Attribute) or node.attr == "import_module":
            if (name := binding_name(node)) is not None:
                bind(name)
        stack.extend((child, scope, child if child in guarded else statement)
                     for child in ast.iter_child_nodes(node))

    for scope, declaration in escaping:
        for name in declaration.names:
            if name not in bindings[scope]:
                continue
            outer = tree if isinstance(declaration, ast.Global) else parents[scope]
            while outer is not None and name not in bindings[outer]:
                outer = parents[outer]
            if outer is not None:
                bindings[outer][name] = None
                externally_written[outer].add(name)

    def stable_kind(scope, name):
        while scope is not None:
            if "*" in bindings[scope]:
                break
            if name in bindings[scope]:
                return bindings[scope][name]
            scope = parents[scope]
        return None

    def invalidate(live, names):
        if "*" in names:
            live.clear()
        else:
            for name in names:
                live.pop(name, None)

    def block_writes(body):
        """Names that could carry a different value into the next iteration."""
        stack = list(body)
        names = set()
        while stack:
            stmt = stack.pop()
            names.update(writes.get(stmt, ()))
            for nested in _branch_bodies(stmt):
                stack.extend(nested)
        return names

    patched = set()
    for scope, parent in parents.items():
        def kind_for(live, name):
            if name in live:
                return live[name]
            if name not in bindings[scope] and "*" not in bindings[scope]:
                return stable_kind(parent, name)
            return None

        def walk_block(body, live):
            touched = set()
            for statement in body:
                repeated = block_writes(statement.body) if isinstance(statement, _LOOP_NODES) else ()
                if isinstance(statement, ast.While):
                    invalidate(live, repeated)  # The condition itself can run again.
                for owner, contexts in patches.get(statement, ()):
                    # A decorated generator returns its iterator before its body runs.
                    if owner in generator_functions:
                        continue
                    if any(kind_for(live, base) == kind and (target is None or kind_for(live, target) == "importlib")
                           for base, kind, target in contexts):
                        patched.update(child for stmt in owner.body for child in ast.walk(stmt)
                                       if isinstance(child, (ast.Call, ast.ImportFrom)))
                invalidate(live, early_writes.get(statement, ()))
                for call, name, expected in calls.get(statement, ()):
                    if kind_for(live, name) != expected:
                        continue
                    if ((statement in generators or isinstance(statement, _TRY_NODES))
                            and stable_kind(scope, name) != expected):
                        continue
                    if expected == "importlib" and call in patched:
                        continue
                    if match := _literal_module_import(call):
                        yield match
                changes = writes.get(statement, {})
                touched.update(changes)
                for name, kind in changes.items():
                    if (kind and name not in externally_written[scope]
                            and not (kind == "importlib.import_module" and statement in patched)):
                        live[name] = kind
                    else:
                        live.pop(name, None)
                branches = _branch_bodies(statement)
                if not branches:
                    continue
                if isinstance(statement, ast.Match):
                    entering = live.copy()
                    changed = set()
                    for case in statement.cases:
                        changed.update((yield from walk_block((case,), entering.copy())))
                        # A failed guard may leave pattern captures bound.
                        invalidate(entering, writes.get(case, ()))
                    invalidate(live, changed)
                    touched.update(changed)
                    continue
                if isinstance(statement, ast.match_case):
                    touched.update((yield from walk_block(statement.body, live)))
                    continue
                if isinstance(statement, _LOOP_NODES):
                    invalidate(live, repeated)
                    touched.update((yield from walk_block(statement.body, live.copy())))
                    changed = yield from walk_block(statement.orelse, live.copy())
                    invalidate(live, changed)
                    touched.update(changed)
                    continue
                completed = live.copy()
                changed = yield from walk_block(statement.body, completed)
                if isinstance(statement, ast.If):
                    other = live.copy()
                    changed.update((yield from walk_block(statement.orelse, other)))
                    live.clear()
                    live.update((n, k) for n, k in completed.items() if other.get(n) == k)
                else:
                    # Exceptions can leave the body after any write. Only
                    # unchanged incoming bindings are safe in handlers or later.
                    invalidate(live, changed)
                    if isinstance(statement, _TRY_NODES):
                        changed.update((yield from walk_block(statement.orelse, completed)))
                        for handler in statement.handlers:
                            changed.update((yield from walk_block(handler.body, live.copy())))
                        invalidate(live, changed)
                        changed.update((yield from walk_block(statement.finalbody, live.copy())))
                        invalidate(live, changed)
                touched.update(changed)
            return touched

        body = scope.body if isinstance(scope.body, list) else (scope.body,)
        yield from walk_block(body, {})


def _argument(call, name, position):
    return (call.args[position] if len(call.args) > position else
            next((kw.value for kw in call.keywords if kw.arg == name), None))


def _literal_argument(call, name, position):
    arg = _argument(call, name, position)
    return arg if isinstance(arg, ast.Constant) and isinstance(arg.value, str) else None


def _literal_module_import(call):
    if (len(call.args) > 2 or any(kw.arg not in ("name", "package") for kw in call.keywords)
            or any(isinstance(arg, ast.Starred) for arg in call.args)
            or any(kw.arg in ("name", "package")[:len(call.args)] for kw in call.keywords)):
        return None
    literal = _literal_argument(call, "name", 0)
    if literal is None or literal.lineno != literal.end_lineno:
        return None
    target = literal.value
    if target.startswith("."):
        package = _literal_argument(call, "package", 1)
        if package is None or not package.value:
            return None
        try:
            target = resolve_name(target, package.value)
        except (ImportError, ValueError):
            return None
    if not all(part.isidentifier() for part in target.split(".")):
        return None
    return literal, target
