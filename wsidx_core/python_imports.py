"""Resolve local Python modules from actual import statements in indexed files."""

import ast
import os
import posixpath
from pathlib import PurePosixPath
import re
from collections import defaultdict
from importlib.util import resolve_name
from unicodedata import normalize

from wsidx_core.contracts import PYTHON_IMPORT_REVISION as REVISION, SUBMODULE_CANDIDATE
from wsidx_core.python_syntax import parse_source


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


def _indexed_import(position, snippet_pad):
    snippet = position.get("snippet")
    literal = position.get("token_literal")
    start = position.get("token_offset")
    if not snippet or not literal or not isinstance(start, int):
        return None
    end = start + len(literal)
    # A clipped identifier or alias could parse as another valid name.
    if not 0 <= start < snippet_pad or len(snippet) - end >= snippet_pad or snippet[start:end] != literal:
        return None
    tree, _ = parse_source(snippet, "<indexed import>")
    if tree is None:
        return None
    name = normalize("NFKC", literal)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            offset = _character_offset(snippet, node.col_offset)
            match = FROM_MODULE.match(snippet, offset)
            if match and match.span(1) == (start, end) and name == "." * node.level + (node.module or ""):
                return (literal,), tuple(node.names), True
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if name != alias.name or _character_offset(snippet, alias.col_offset) != start:
                    continue
                if isinstance(node, ast.ImportFrom):
                    return (literal, node.level, node.module), (alias,), False
                if alias.asname or "." not in alias.name:
                    return (literal,), (alias,), False
                return (literal,), (), False
    return None


def _indexed_imports(edge, snippet_pad):
    primary = _indexed_import(edge, snippet_pad)
    if primary is None:
        return
    key, names, from_module = primary
    yield 1, edge, names, from_module
    for number, position in enumerate(edge.get("additional_occurrences", ()), 2):
        parsed = _indexed_import(position, snippet_pad)
        # The stored verification applies to the primary resolution. Another
        # spelling or alias-token context may have different candidates.
        if parsed is not None and parsed[0] == key:
            yield number, position, parsed[1], parsed[2]


def matching_import_name(first, second, snippet_pad):
    """Match stored import names for navigation without inferring runtime bindings."""
    if not isinstance(snippet_pad, int) or snippet_pad <= 0:
        return {}
    bound = {alias.asname or alias.name for _, _, names, _ in _indexed_imports(first, snippet_pad)
             for alias in names if alias.name != "*"}
    if not bound:
        return {}
    for occurrence, position, names, from_module in _indexed_imports(second, snippet_pad):
        if from_module:
            name = next((alias.name for alias in names if alias.name in bound), None)
            if name is not None:
                return {"state": "candidate", "name": name, "line": position["line"], "occurrence": occurrence}
    return {}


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


def initializer_bindings(text):
    """Return True for passive, False for opaque, or a list of known package bindings."""
    if text is None:
        return False
    tree, error = parse_source(text, "__init__.py")
    if error:
        return False
    bound = set()
    passive = True
    for node in tree.body:
        if isinstance(node, ast.Pass) or (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
                                          and isinstance(node.value.value, str)):
            continue
        passive = False
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                bound.add(alias.asname or alias.name.partition(".")[0])
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if not isinstance(target, ast.Name):
                    return False
            # A bare annotation can run code but does not assign the annotated name.
            if node.value is not None:
                bound.update(target.id for target in targets)
        else:
            # Conditional exports, globals() mutations etc. need runtime evidence.
            return False
    if "*" in bound or "__getattr__" in bound:
        return False
    return True if passive else sorted(bound)


def read_imports(text, path, files, initializer, panel_anchors=False, root_package="", namespace_package="",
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

    def add(node, paths, pattern, group=0, external=None, *, form="python-import"):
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
            form, token = (form, literal) if paths else ("external-python-import", external)
            result[line_number].append(
                (form, token, match.start(group), literal, paths))

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                paths = absolute_paths(alias.name)
                add(alias, paths, IMPORT_NAME, external=alias.name if panel_anchors else None)
        elif isinstance(node, ast.ImportFrom):
            external = None
            package_init = None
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
                if len(paths) != 1 or posixpath.basename(paths[0]) != "__init__.py":
                    continue
                package_init = paths[0]
                parent = posixpath.dirname(paths[0])
                paths_for = lambda name: _module_candidates((parent,), name, files)
            else:
                # "from . import child" can also refer to an attribute of the parent.
                parent_init = posixpath.join(*directory_parts[:len(directory_parts) + 1 - node.level], "__init__.py")
                if parent_init != path and parent_init in files:
                    package_init = parent_init
            for alias in node.names:
                if alias.name == "*":
                    continue
                paths = paths_for(alias.name)
                form = "python-import"
                if paths and package_init:
                    bound = initializer(package_init)
                    if bound is not True:
                        if bound is False or alias.name in bound:
                            continue
                        form = SUBMODULE_CANDIDATE
                add(alias, paths, IMPORT_NAME, form=form, external=f"{external}.{alias.name}"
                    if not node.module and external else None)
    if "import_module" in text and not absolute_paths("importlib"):
        from wsidx_core.python_dynamic_imports import literal_import_calls

        recognize_mock = "unittest" in text and not (absolute_paths("unittest") or absolute_paths("unittest.mock"))
        for literal, target in literal_import_calls(tree, recognize_mock=recognize_mock):
            paths = absolute_paths(target)
            if paths or panel_anchors:
                line = lines[literal.lineno - 1]
                start = _character_offset(line, literal.col_offset)
                end = _character_offset(line, literal.end_col_offset)
                form = "python-dynamic-import" if paths else "external-python-dynamic-import"
                result[literal.lineno].append((form, target, start, line[start:end], paths))
    return dict(result), None
