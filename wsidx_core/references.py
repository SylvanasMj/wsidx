"""Recognize literal references without restricting indexed targets to a fixed suffix list."""

import posixpath
import re

from wsidx_core.content_profile import BINARY_EXT, CODE_EXT, DOC_EXT
from wsidx_core.content_readers import CONTENT_MODULES


REVISION = 3
FILENAME = r"(?<![\w.-])[\w][\w.-]*\.[\w-]+"
FILE_REFERENCE = re.compile(
    r"""(?P<quote>["'`])(?P<relative>\.{1,2}/[^"'`\r\n]+)(?P=quote)"""
    rf"|(?P<filename>{FILENAME})"
)
K_NUMBER = re.compile(r"\bK(\d{1,4})\b")
EXTERNAL_EXTENSIONS = BINARY_EXT | CODE_EXT | DOC_EXT | CONTENT_MODULES.keys() | {
    ".jsx", ".tsx", ".cjs", ".mts", ".cts", ".vue", ".svelte", ".html", ".css",
    ".scss", ".svg", ".ipynb", ".jsonc", ".proto", ".csproj", ".sln",
}


def references_at(line, names, numbered, source_dir, indexed_paths, panel_anchors=False):
    """Yield one observation per spelling per line, with its local path candidates."""
    seen = set()
    for match in FILE_REFERENCE.finditer(line):
        relative = match.group("relative")
        if relative:
            target = posixpath.normpath(posixpath.join(source_dir, relative))
            if target in indexed_paths:
                key = ("relative-path", target, True)
                if key not in seen:
                    seen.add(key)
                    yield key[0], key[1], match.start("relative"), relative, (target,)
                continue
            if panel_anchors:
                key = ("relative-path", target, False)
                if key not in seen:
                    seen.add(key)
                    yield key[0], key[1], match.start("relative"), relative, ()
                continue
            if not target.startswith("../"):
                continue
            # Leave an external anchor for sibling spaces. Do not resolve it locally by basename.
            literal = posixpath.basename(relative)
            offset = match.end("relative") - len(literal)
            paths = ()
        else:
            literal = match.group("filename")
            offset = match.start("filename")
            paths = names.get(literal.lower(), ())
        token = literal.lower()
        key = ("filename", token, bool(paths))
        suffix = posixpath.splitext(token)[1]
        if key not in seen and (paths or suffix in EXTERNAL_EXTENSIONS):
            seen.add(key)
            yield key[0], key[1], offset, literal, paths

    seen.clear()
    for match in K_NUMBER.finditer(line):
        token = "K" + str(int(match.group(1)))
        if token not in seen:
            seen.add(token)
            yield "knumber", token, match.start(), match.group(), numbered.get(token, ())
