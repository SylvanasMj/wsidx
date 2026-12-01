"""Resolve local Python modules from actual import statements in indexed files."""

import ast
import os
import posixpath
from pathlib import PurePosixPath
import re
from collections import defaultdict
from importlib.util import resolve_name

from wsidx_core.python_syntax import binding_name, parse_source


REVISION = 6
FROM_MODULE = re.compile(r"from[ \t]+([.\w]+)")
IMPORT_NAME = re.compile(r"[\w.]+")


def root_package(root):
    """Qualified name when the indexed directory itself is a regular package."""
    names = []
    while os.path.isfile(os.path.join(root, "__init__.py")):
        parent, name = os.path.split(root)
        if not name.isidentifier():
            break
        names.append(name)
        root = parent
    return ".".join(reversed(names))


def namespace_prefix(registered_path, regular):
    """A mounted target can also be reached from the workspace or its src root."""
    if registered_path and registered_path != "src":
        parts = registered_path.removeprefix("src/").split("/")
        prefix = ".".join(parts)
        if all(part.isidentifier() for part in parts) and prefix != regular:
            return prefix
    return None


def package_profile(root, registered_path):
    regular = root_package(root)
    profile = {"python_root_package": regular} if regular else {}
    if prefix := namespace_prefix(registered_path, regular):
        profile["python_namespace_package"] = prefix
    return profile


def _module_candidates(roots, dotted_name, files):
    relative = dotted_name.replace(".", "/")
    paths = set()
    for root in roots:
        package = posixpath.join(root, relative)
        paths.update(path for path in (package + ".py", package + "/__init__.py") if path in files)
    return tuple(sorted(paths))


def _character_offset(line, byte_offset):
    return len(line.encode("utf-8")[:byte_offset].decode("utf-8"))


def _roots_for(path, files):
    directory = posixpath.dirname(path)
    package_root = directory
    while package_root and posixpath.join(package_root, "__init__.py") in files:
        package_root = posixpath.dirname(package_root)
    return tuple(dict.fromkeys((package_root, "src", "")))


def _file_ancestor(expression, parents):
    match expression:
        case ast.Subscript(
            value=ast.Attribute(value=resolved, attr="parents"),
            slice=ast.Constant(value=level),
        ) if type(level) is int and 0 <= level < len(parents):
            match resolved:
                case ast.Call(
                    func=ast.Attribute(
                        value=ast.Call(func=ast.Name(id="Path"), args=[ast.Name(id="__file__")], keywords=[]),
                        attr="resolve",
                    ),
                    args=[],
                    keywords=[],
                ):
                    return "/".join(parents[level].parts)
    return None


def _declared_roots(tree, path):
    """Recognize literal, workspace-local sys.path additions based on the source path."""
    imports_sys = any(isinstance(stmt, ast.Import)
                      and any(item.name == "sys" and not item.asname for item in stmt.names)
                      for stmt in tree.body)
    imports_path = any(isinstance(stmt, ast.ImportFrom) and not stmt.level and stmt.module == "pathlib"
                       and any(item.name == "Path" and not item.asname for item in stmt.names)
                       for stmt in tree.body)
    if not (imports_sys and imports_path):
        return ()

    parents = PurePosixPath(path).parents
    roots = []
    names = {"sys", "Path", "str", "__file__"}
    for node in ast.walk(tree):
        match node:
            case ast.Name(id=name, ctx=ast.Store() | ast.Del()) | ast.arg(arg=name) if name in names:
                return ()
            case ast.alias(asname=name) if name in names:
                return ()
            case ast.Call(
                func=ast.Attribute(value=ast.Attribute(value=ast.Name(id="sys"), attr="path"), attr="insert"),
                args=[ast.Constant(value=position),
                      ast.Call(func=ast.Name(id="str"), args=[expression], keywords=[])],
                keywords=[],
            ) if type(position) is int and position == 0:
                root = _file_ancestor(expression, parents)
                if root is not None:
                    roots.append(root)
    return tuple(dict.fromkeys(roots))


def passive_initializer(text):
    """Recognize package initializers that do not bind names or run imports."""
    if text is None:
        return False
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return False
    return all(
        isinstance(node, ast.Pass)
        or (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str))
        for node in tree.body
    )


def _literal_calls(tree):
    """Find calls with an unambiguous importlib binding in an enclosing scope."""
    parents = {tree: None}
    bindings = defaultdict(dict)
    calls = []
    escaping = []
    stack = [(tree, tree)]

    def bind(scope, name, kind=None, line=0):
        # Conflicting bindings make the calling convention unknown.
        previous, first = bindings[scope].get(name, (kind, line))
        bindings[scope][name] = (kind if previous == kind else None, min(first, line))

    while stack:
        node, scope = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            if hasattr(node, "name"):
                bind(scope, node.name)
            parents[node] = parents[scope] if isinstance(scope, ast.ClassDef) else scope
            # Decorators, defaults and base classes are evaluated in the outer scope.
            body = node.body if isinstance(node.body, list) else (node.body,)
            stack.extend((child, node) for child in body)
            stack.extend((child, scope) for child in getattr(node, "decorator_list", ()))
            if isinstance(node, ast.ClassDef):
                stack.extend((child, scope) for child in (*node.bases, *node.keywords))
            else:
                args = node.args
                for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg):
                    if arg is not None:
                        bind(node, arg.arg)
                stack.extend((value, scope) for value in (*args.defaults, *args.kw_defaults) if value is not None)
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                kind = None
                if isinstance(node, ast.Import) and alias.name == "importlib":
                    kind = "module"
                elif (isinstance(node, ast.ImportFrom) and not node.level
                      and node.module == "importlib" and alias.name == "import_module"):
                    kind = "function"
                bind(scope, binding_name(alias), kind, node.lineno)
            continue  # Each alias was already classified in its import statement.
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            escaping.append((scope, node))
        elif isinstance(node, ast.Call):
            calls.append((node, scope))
        elif not isinstance(node, ast.Attribute) or node.attr == "import_module":
            if (name := binding_name(node)) is not None:
                bind(scope, name)
        stack.extend((child, scope) for child in ast.iter_child_nodes(node))

    for scope, declaration in escaping:
        for name in declaration.names:
            if name not in bindings[scope]:
                continue
            outer = tree if isinstance(declaration, ast.Global) else parents[scope]
            while outer is not None and name not in bindings[outer]:
                outer = parents[outer]
            if outer is not None:
                bind(outer, name)

    for call, scope in calls:
        func = call.func
        if isinstance(func, ast.Name):
            name, expected = func.id, "function"
        elif (isinstance(func, ast.Attribute) and func.attr == "import_module"
              and isinstance(func.value, ast.Name)):
            name, expected = func.value.id, "module"
        else:
            continue
        call_scope = scope
        while scope is not None and name not in bindings[scope] and "*" not in bindings[scope]:
            scope = parents[scope]
        if scope is None or "*" in bindings[scope]:
            continue
        kind, line = bindings[scope][name]
        if kind == expected and (scope is not call_scope or call.lineno >= line):
            match = _literal_module_import(call)
            if match:
                yield match


def _literal_argument(call, name, position):
    arg = (call.args[position] if len(call.args) > position else
           next((kw.value for kw in call.keywords if kw.arg == name), None))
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


def read_imports(text, path, files, is_passive_initializer, panel_anchors=False, root_package="", namespace_package="",
                 *, parsed=None):
    """Return line-based evidence and an optional parse error."""
    if "import" not in text:
        return {}, None
    tree, error = parsed if parsed is not None else parse_source(text, path)
    if error:
        return {}, error

    absolute_roots = () if root_package else _roots_for(path, files)
    if "__file__" in text:
        absolute_roots += _declared_roots(tree, path)
    directory_parts = posixpath.dirname(path).split("/") if "/" in path else []
    lines = text.split("\n")
    result = defaultdict(list)

    prefixes = tuple(name for name in (root_package, namespace_package) if name)

    def package_paths(module):
        result = set()
        for prefix in prefixes:
            if module == prefix and "__init__.py" in files:
                result.add("__init__.py")
            elif module.startswith(prefix + "."):
                result.update(_module_candidates(("",), module[len(prefix) + 1:], files))
        return tuple(sorted(result))

    def absolute_paths(module):
        if not prefixes:
            return _module_candidates(absolute_roots, module, files)
        local = package_paths(module)
        if absolute_roots:  # Explicit sys.path additions can supply another candidate.
            return tuple(sorted(set(local).union(_module_candidates(absolute_roots, module, files))))
        return local

    def add(node, paths, pattern, group=0, external=None):
        if not paths and not external:
            return
        line_number = node.lineno
        line = lines[line_number - 1]
        column = _character_offset(line, node.col_offset)
        match = pattern.match(line, column)
        if pattern is FROM_MODULE and not match:
            # A backslash may separate the 'from' keyword and its module.
            while line.rstrip().endswith("\\") and line_number < node.end_lineno:
                line_number += 1
                line = lines[line_number - 1]
                match = IMPORT_NAME.match(line, len(line) - len(line.lstrip()))
                if match:
                    group = 0
                    break
        if match:
            literal = match[group]
            form, token = ("python-import", literal) if paths else ("external-python-import", external)
            result[line_number].append(
                (form, token, match.start(group), literal, paths))

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                paths = absolute_paths(alias.name)
                add(alias, paths, IMPORT_NAME, external=alias.name if panel_anchors else None)
        elif isinstance(node, ast.ImportFrom):
            external = None
            if not node.level:
                paths_for = absolute_paths
                external = node.module
            elif prefixes:
                package = ".".join((namespace_package or root_package, *directory_parts))
                try:
                    parent = resolve_name("." * node.level, package)
                except (ValueError, ImportError):
                    continue
                paths_for = lambda name: package_paths(f"{parent}.{name}")
                external = f"{parent}.{node.module}" if node.module else parent
            elif node.level <= len(directory_parts):
                parent = "/".join(directory_parts[:len(directory_parts) + 1 - node.level])
                paths_for = lambda name: _module_candidates((parent,), name, files)
            else:
                continue
            if not panel_anchors:
                external = None
            if node.module:
                paths = paths_for(node.module)
                add(node, paths, FROM_MODULE, 1, external)
                if not paths:
                    # A namespace package may have importable children but no
                    # __init__.py record of its own.
                    for alias in node.names:
                        if alias.name != "*":
                            qualified = f"{node.module}.{alias.name}"
                            add(alias, paths_for(qualified), IMPORT_NAME,
                                external=f"{external}.{alias.name}" if external else None)
                    continue
                if (len(paths) != 1 or posixpath.basename(paths[0]) != "__init__.py"
                        or not is_passive_initializer(paths[0])):
                    continue
                parent = posixpath.dirname(paths[0])
                paths_for = lambda name: _module_candidates((parent,), name, files)
            for alias in node.names:
                if alias.name != "*":
                    paths = paths_for(alias.name)
                    add(alias, paths, IMPORT_NAME, external=f"{external}.{alias.name}"
                        if not node.module and external else None)
    if "import_module" in text and not absolute_paths("importlib"):
        for literal, target in _literal_calls(tree):
            paths = absolute_paths(target)
            if paths or panel_anchors:
                line = lines[literal.lineno - 1]
                start = _character_offset(line, literal.col_offset)
                end = _character_offset(line, literal.end_col_offset)
                form = "python-dynamic-import" if paths else "external-python-dynamic-import"
                result[literal.lineno].append((form, target, start, line[start:end], paths))
    return dict(result), None
