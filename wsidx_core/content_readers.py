"""Optional workspace analyzers and the file-to-text interface used by queries."""

import os
import sys
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path

from wsidx_core.content_profile import BINARY_EXT
from wsidx_core.file_fingerprint import DEFAULT_CONTENT_CAP_MB
from wsidx_core.text_reader import decode_text, read_at_most, read_text


CONTENT_MODULES = {
    ".docx": "office", ".xlsx": "office", ".pptx": "office", ".pdf": "pdf",
}
MODULES = {
    "office": ("office_content", None),
    "pdf": ("pdf_content", "pypdf"),
    "python-imports": ("python_imports", None),
}
CONTENT_CAP = int(DEFAULT_CONTENT_CAP_MB * 1024 * 1024)
ADDON_DIRECTORY = Path(__file__).resolve().parents[1] / "addons"


def _has_dependency(module, requirement):
    if find_spec(requirement) is not None:
        return True
    # Portable optional wheels belong to the tool distribution, never to the scanned project.
    wheels = sorted((ADDON_DIRECTORY / module).glob(f"{requirement}-*-py3-none-any.whl"))
    if len(wheels) == 1:
        wheel = str(wheels[0])
        sys.path.append(wheel)
        if find_spec(requirement) is not None:
            return True
        sys.path.remove(wheel)
    return False


def _dependency_version(requirement):
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version(requirement)
    except PackageNotFoundError:
        return "unknown"


class AnalysisModules:
    """Resolve capabilities from the installed tool, independent of the workspace."""

    def __init__(self, disabled=()):
        self.enabled = {}
        self.states = {}
        for name, (module_name, requirement) in MODULES.items():
            qualified = f"wsidx_core.{module_name}"
            detail = {"state": "available"}
            dependencies = [requirement] if requirement else []
            if name == "pdf" and sys.version_info < (3, 11):
                dependencies.append("typing_extensions")
            if name in disabled:
                detail["state"] = "disabled"
            elif find_spec(qualified) is None:
                detail["state"] = "module-missing"
            elif (missing := next((dep for dep in dependencies if not _has_dependency(name, dep)), None)):
                detail.update(state="dependency-missing", requires=missing)
            else:
                provider = import_module(qualified)
                self.enabled[name] = provider
                detail["revision"] = provider.REVISION
                if requirement:
                    detail["dependency_version"] = _dependency_version(requirement)
                if len(dependencies) > 1:
                    detail["compatibility_versions"] = {
                        dep: _dependency_version(dep) for dep in dependencies[1:]
                    }
            self.states[name] = detail

    def read(self, path, cap=None, *, size=None):
        """Return text and a read state, using a bounded input for containers."""
        ext = os.path.splitext(path)[1].lower()
        name = CONTENT_MODULES.get(ext)
        if name is None:
            if ext in BINARY_EXT:
                return None, "opaque"
            # The legacy find --content call reads full ordinary text files.
            text = read_text(path, cap, size=size)
            return text, "read" if text is not None else "unreadable"

        provider = self.enabled.get(name)
        if provider is None:
            return None, self.states[name]["state"]
        limit = CONTENT_CAP if cap is None else cap
        try:
            with open(path, "rb") as handle:
                data = read_at_most(handle, limit + 1, size)
        except OverflowError:
            return None, "over-limit"
        except Exception:
            return None, "unreadable"
        return self._extract(provider, data, ext, limit)

    def from_bytes(self, ext, data, cap):
        """Use the same decoder with an already observed file."""
        name = CONTENT_MODULES.get(ext)
        if name is None:
            text = decode_text(data)
            return text, "read" if text is not None else "unreadable"
        provider = self.enabled.get(name)
        if provider is None:
            return None, self.states[name]["state"]
        return self._extract(provider, data, ext, cap)

    @staticmethod
    def _extract(provider, data, ext, limit):
        if len(data) > limit:
            return None, "over-limit"
        try:
            return provider.extract(data, ext, limit)
        except OverflowError:
            return None, "over-limit"
        except Exception:
            # A malformed or unsupported document is a coverage result for that file.
            return None, "unreadable"


def record_content_state(diagnostics, record, state):
    """Describe extraction coverage separately from filename matches."""
    name = CONTENT_MODULES.get(record.get("ext"))
    if name is None:
        return
    observed = diagnostics.setdefault("document_content", {"counts": {}, "samples": []})
    counts = observed["counts"]
    counts[state] = counts.get(state, 0) + 1
    if state not in ("read", "empty") and len(observed["samples"]) < 20:
        observed["samples"].append({"path": record["path"], "module": name, "state": state})
