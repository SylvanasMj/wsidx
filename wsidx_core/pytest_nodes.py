"""Static pytest node suggestions for already-selected Python definitions. No collection or imports of tests."""

import ast
from collections import defaultdict
from heapq import nsmallest

from wsidx_core.python_syntax import binding_name
from wsidx_core.pytest_cases import describe_parameterization


_PYTEST_NODE_CAP = 5


def _pytest_scope(body):
    """Record bindings and visible mutations without treating nested locals as members."""
    bindings = {}
    pending = list(body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            bindings.update(dict.fromkeys(node.names))
            continue
        name = binding_name(node)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("setattr", "delattr"):
            if node.args and isinstance(node.args[0], ast.Name):
                name = node.args[0].id
                bindings[name] = None
        elif name == "*":
            return None
        elif name is not None:
            bindings[name] = None if name in bindings else node
        if not isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            pending.extend(ast.iter_child_nodes(node))
    return bindings


def _pytest_class_enabled(node, members, inherited):
    if "__test__" not in members:
        return inherited
    binding = members["__test__"]
    for stmt in node.body:
        if isinstance(stmt, ast.Assign):
            targets = stmt.targets
        elif isinstance(stmt, ast.AnnAssign):
            targets = [stmt.target]
        else:
            continue
        if binding in targets and isinstance(stmt.value, ast.Constant) and stmt.value.value is True:
            return True
    return False


class PytestCandidates:
    """Suggest conventional node IDs from syntax without imports or collection."""

    def __init__(self, tree, path):
        self.path = path
        self.module = None
        self.members = {}
        self.children = defaultdict(list)
        self.collectible = set()
        self.pytest_names = set()
        self.pytest_marks = set()
        filename = path.rsplit("/", 1)[-1]
        if "::" in path or not (filename.startswith("test_") or filename.endswith("_test.py")):
            return
        self.module = _pytest_scope(tree.body)
        if self.module is None or "__test__" in self.module:
            self.module = None
            return

        # Only names in module scope can shadow these classes or the pytest module.
        self.pytest_names = {
            alias.asname or alias.name for stmt in tree.body if isinstance(stmt, ast.Import) for alias in stmt.names
            if alias.name == "pytest" and self.module.get(alias.asname or alias.name) is alias
        }
        self.pytest_marks = {
            alias.asname or alias.name
            for stmt in tree.body if isinstance(stmt, ast.ImportFrom) and not stmt.level and stmt.module == "pytest"
            for alias in stmt.names if alias.name == "mark" and self.module.get(alias.asname or alias.name) is alias
        }
        classes, enabled = {}, {}
        for node in tree.body:
            if (not isinstance(node, ast.ClassDef) or self.module.get(node.name) is not node
                    or node.keywords or not self._known_decorators(node)):
                continue
            base = None
            if node.bases:
                if len(node.bases) != 1 or not isinstance(node.bases[0], ast.Name):
                    continue
                name = node.bases[0].id
                base = classes.get(name)
                if base is None and not (name == "object" and name not in self.module):
                    continue
            members = _pytest_scope(node.body)
            if members is None or "__init__" in members or "__new__" in members:
                continue
            classes[node.name] = node
            self.members[node] = members
            if base is not None:
                self.children[base].append(node)
            enabled[node] = _pytest_class_enabled(node, members, enabled.get(base, True))
            if enabled[node] and node.name.startswith("Test"):
                self.collectible.add(node)

    def _mark_binding(self, mark):
        if isinstance(mark, ast.Attribute):
            namespace = mark.value
            if isinstance(namespace, ast.Attribute) and namespace.attr == "mark":
                if isinstance(namespace.value, ast.Name) and namespace.value.id in self.pytest_names:
                    return namespace.value.id
            elif isinstance(namespace, ast.Name) and namespace.id in self.pytest_marks:
                return namespace.id
        return None

    def _known_decorators(self, definition, members=()):
        for decorator in definition.decorator_list:
            mark = decorator.func if isinstance(decorator, ast.Call) else decorator
            binding = self._mark_binding(mark)
            if binding is None or binding in members:
                return False
        return True

    def parameterization(self, owner, function, lines=None):
        if not function.decorator_list or (owner is not None and owner not in self.members):
            return []
        members = self.members.get(owner, {})
        decorators = [
            decorator for decorator in function.decorator_list
            if isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Attribute)
            and decorator.func.attr == "parametrize"
            and (binding := self._mark_binding(decorator.func)) is not None and binding not in members
        ]
        return describe_parameterization(decorators, lines, self.pytest_names.difference(members))

    def for_definition(self, owner, function):
        nodes = []
        known = 0
        if self.module is not None and self._known_decorators(function, self.members.get(owner, ())):
            if owner is None and self.module.get(function.name) is function:
                nodes.append({"nodeid": f"{self.path}::{function.name}", "basis": "direct-definition"})
                known = 1
            elif owner in self.members and self.members[owner].get(function.name) is function:
                candidates = []
                pending = [owner]
                while pending:
                    cls = pending.pop()
                    if cls is not owner and function.name in self.members[cls]:
                        continue
                    if cls in self.collectible:
                        candidates.append(cls)
                    pending.extend(self.children.get(cls, ()))
                known = len(candidates)
                for cls in nsmallest(_PYTEST_NODE_CAP, candidates, key=lambda candidate: candidate.lineno):
                    nodes.append({
                        "nodeid": f"{self.path}::{cls.name}::{function.name}", "class_line": cls.lineno,
                        "basis": "direct-definition" if cls is owner else "same-file-inheritance",
                    })
        return {"verification_state": "unverified", "nodes": nodes, "known": known, "truncated": known > len(nodes)}
