"""Resolve local Python modules from actual import statements in indexed files."""

import ast
import posixpath
from pathlib import PurePosixPath
import re
from collections import defaultdict
from importlib.util import resolve_name


REVISION = 3
FROM_MODULE = re.compile(r"from[ \t]+([.\w]+)")
IMPORT_NAME = re.compile(r"[\w.]+")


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
    return tuple(dict.fromkeys((package_root, directory, "src", "")))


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


def _importlib_aliases(tree):
    modules, functions = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.asname or alias.name for alias in node.names
                           if alias.name == "importlib")
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "importlib":
            functions.update(alias.asname or alias.name for alias in node.names
                             if alias.name == "import_module")
    return modules, functions


def _literal_argument(call, name, position):
    arg = (call.args[position] if len(call.args) > position else
           next((kw.value for kw in call.keywords if kw.arg == name), None))
    return arg if isinstance(arg, ast.Constant) and isinstance(arg.value, str) else None


def _literal_module_import(call, modules, functions):
    func = call.func
    if isinstance(func, ast.Name):
        if func.id not in functions:
            return None
    elif not (isinstance(func, ast.Attribute) and func.attr == "import_module"
              and isinstance(func.value, ast.Name) and func.value.id in modules):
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


def read_imports(text, path, files, is_passive_initializer, panel_anchors=False):
    """Return line-based evidence and an optional parse error."""
    if "import" not in text:
        return {}, None
    try:
        tree = ast.parse(text, filename=path)
    except (SyntaxError, ValueError, RecursionError) as exc:
        return {}, {"line": getattr(exc, "lineno", None), "kind": type(exc).__name__}

    absolute_roots = _roots_for(path, files)
    if "__file__" in text:
        absolute_roots += _declared_roots(tree, path)
    directory_parts = posixpath.dirname(path).split("/") if "/" in path else []
    lines = text.split("\n")
    result = defaultdict(list)
    modules, functions = _importlib_aliases(tree) if panel_anchors and "import_module" in text else ((), ())

    def add(node, paths, pattern, group=0, external=None):
        if not paths and not external:
            return
        line = lines[node.lineno - 1]
        column = _character_offset(line, node.col_offset)
        match = pattern.match(line, column)
        if match:
            literal = match[group]
            form, token = ("python-import", literal) if paths else ("external-python-import", external)
            result[node.lineno].append(
                (form, token, match.start(group), literal, paths))

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                paths = _module_candidates(absolute_roots, alias.name, files)
                add(alias, paths, IMPORT_NAME, external=alias.name if panel_anchors else None)
        elif isinstance(node, ast.ImportFrom):
            if node.level > len(directory_parts):
                continue
            if node.level:
                parent = "/".join(directory_parts[:len(directory_parts) + 1 - node.level])
                roots = (parent,)
            else:
                roots = absolute_roots
            if node.module:
                paths = _module_candidates(roots, node.module, files)
                external = node.module if panel_anchors and not node.level else None
                add(node, paths, FROM_MODULE, 1, external)
                if external and not paths:
                    for alias in node.names:
                        if alias.name != "*":
                            add(alias, (), IMPORT_NAME, external=f"{external}.{alias.name}")
                if (len(paths) != 1 or not paths[0].endswith("/__init__.py")
                        or not is_passive_initializer(paths[0])):
                    continue
                roots = (posixpath.dirname(paths[0]),)
            for alias in node.names:
                if alias.name != "*":
                    paths = _module_candidates(roots, alias.name, files)
                    add(alias, paths, IMPORT_NAME)
        elif (modules or functions) and isinstance(node, ast.Call):
            dynamic = _literal_module_import(node, modules, functions)
            if dynamic:
                literal, target = dynamic
                if _module_candidates(absolute_roots, target, files):
                    continue
                line = lines[literal.lineno - 1]
                start = _character_offset(line, literal.col_offset)
                end = _character_offset(line, literal.end_col_offset)
                result[literal.lineno].append(
                    ("external-python-dynamic-import", target, start, line[start:end], ()))
    return dict(result), None
