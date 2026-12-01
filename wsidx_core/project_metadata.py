"""Read declared entry points and scripts from selected workspace manifests."""

import json
import posixpath

from wsidx_core.content_readers import CONTENT_CAP


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _declarations(data, is_python):
    if is_python:
        project = _mapping(data.get("project"))
        for field in ("scripts", "gui-scripts"):
            for name, value in _mapping(project.get(field)).items():
                yield f"project.{field}", name, value, "entry"
    else:
        for field in ("main", "module"):
            yield field, field, data.get(field), "entry"
        bins = data.get("bin")
        if isinstance(bins, str):
            package = data.get("name")
            name = package.rsplit("/", 1)[-1] if isinstance(package, str) else "bin"
            yield "bin", name, bins, "entry"
        else:
            for name, value in _mapping(bins).items():
                yield "bin", name, value, "entry"
        for name, value in _mapping(data.get("scripts")).items():
            role = "test" if name == "test" or name.startswith("test:") else "script"
            yield "scripts", name, value, role


def _indexed_targets(path, value, is_python, paths):
    parent = posixpath.dirname(path)
    if is_python:
        module, separator, symbol = value.partition(":")
        parts = module.split(".")
        if not separator or not symbol.strip() or not all(part.isidentifier() for part in parts):
            return []
        stem = "/".join(parts)
        candidates = [posixpath.join(root, file)
                      for root in (parent, posixpath.join(parent, "src"))
                      for file in (stem + ".py", stem + "/__init__.py")]
    else:
        candidates = [posixpath.normpath(posixpath.join(parent, value.replace("\\", "/")))]
    return [item for item in candidates if item in paths]


def read_project_declarations(root, path, paths, limit):
    """Read only the shown manifest, using the index to locate declared targets."""
    name = posixpath.basename(path).lower()
    if name not in ("pyproject.toml", "package.json"):
        return None
    is_python = name == "pyproject.toml"
    if is_python:
        try:
            import tomllib
        except ImportError:
            return {"state": "toml-parser-unavailable"}
    file = root / path
    try:
        if not file.resolve().is_relative_to(root) or not file.is_file():
            return {"state": "unreadable"}
        with file.open("rb") as handle:
            data = handle.read(CONTENT_CAP + 1)
        if len(data) > CONTENT_CAP:
            return {"state": "over-limit"}
        manifest = tomllib.loads(data.decode("utf-8-sig")) if is_python else json.loads(data)
    except (OSError, RuntimeError):
        return {"state": "unreadable"}
    except (ValueError, RecursionError):
        return {"state": "invalid"}
    if not isinstance(manifest, dict):
        return {"state": "invalid"}

    declarations = []
    known = 0
    for field, name, value, role in _declarations(manifest, is_python):
        if not isinstance(value, str) or not value.strip():
            continue
        known += 1
        if len(declarations) >= limit:
            continue
        entry = {"field": field, "name": name, "role": role, "value": value[:4096]}
        if len(value) > len(entry["value"]):
            entry["value_truncated"] = True
        elif role == "entry":
            entry["indexed_targets"] = _indexed_targets(path, value, is_python, paths)
        declarations.append(entry)
    return {"state": "read", "known": known, "truncated": known > len(declarations),
            "records": declarations}
