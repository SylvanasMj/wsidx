"""Recognize literal references without restricting indexed targets to a fixed suffix list."""

import posixpath
import re
from urllib.parse import unquote

from wsidx_core.content_profile import BINARY_EXT, CODE_EXT, DOC_EXT
from wsidx_core.content_readers import CONTENT_MODULES
from wsidx_core.contracts import REFERENCE_REVISION as REVISION


FILENAME = r"(?<![\w.-])[\w][\w.-]*\.[\w-]+"
FILE_REFERENCE = re.compile(
    r"""(?P<quote>["'`])(?P<relative>\.{1,2}/[^"'`\r\n]+)(?P=quote)"""
    rf"|(?P<filename>{FILENAME})"
)
K_NUMBER = re.compile(r"\bK(\d{1,4})\b")
MARKDOWN_EXTENSIONS = {".md", ".markdown", ".mdown", ".mkd", ".mdx"}
# An inline link owns its label, destination and optional title. Scanning those
# again for bare filenames would turn an explicit target into same-name guesses.
MARKDOWN_LINK = re.compile(
    r"""!?\[(?:\\.|[^\[\]\\]|\[[^\[\]]*\])*\]\([ \t]*"""
    r"""(?:<(?P<angle>(?:\\.|[^<>\\])*)>|(?P<bare>(?:\\.|[^\s()\\]|\((?:\\.|[^\s()\\])*\))*))"""
    r"""(?:[ \t]+(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\((?:\\.|[^()\\])*\)))?[ \t]*\)"""
)
URI_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*:")
EXTERNAL_EXTENSIONS = BINARY_EXT | CODE_EXT | DOC_EXT | CONTENT_MODULES.keys() | {
    ".jsx", ".tsx", ".cjs", ".mts", ".cts", ".vue", ".svelte", ".html", ".css",
    ".scss", ".svg", ".ipynb", ".jsonc", ".proto", ".csproj", ".sln",
}


def references_at(line, names, numbered, source_dir, indexed_paths, panel_anchors=False, *, markdown=False):
    """Yield one observation per spelling per line, with its local path candidates."""
    if markdown and "](" in line:
        yield from _markdown_references(line, names, numbered, source_dir, indexed_paths, panel_anchors)
        return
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


def _markdown_references(line, names, numbered, source_dir, indexed_paths, panel_anchors):
    def plain(start, end):
        for form, token, offset, literal, paths in references_at(
                line[start:end], names, numbered, source_dir, indexed_paths, panel_anchors):
            key = form, token, bool(paths)
            if key not in seen:
                seen.add(key)
                yield form, token, start + offset, literal, paths

    seen = set()
    end = 0
    for link in MARKDOWN_LINK.finditer(line):
        if link.start() > end:
            yield from plain(end, link.start())
        end = link.end()
        group = "angle" if link.group("angle") is not None else "bare"
        literal = link.group(group)
        path = literal.partition("#")[0].partition("?")[0]
        if not path or URI_SCHEME.match(path) or path.startswith("/"):
            continue
        path = unquote(re.sub(r"\\([^\w\s])", r"\1", path))
        if path.startswith("/") or path.endswith("/"):
            continue
        target = posixpath.normpath(posixpath.join(source_dir, path))
        present = target in indexed_paths
        if present or panel_anchors:
            yield "relative-path", target, link.start(group), literal, (target,) if present else ()
    if end < len(line):
        yield from plain(end, len(line))
