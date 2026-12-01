"""Source spans of inline and file-scoped Markdown reference links."""

import re
from bisect import bisect_right


EXTENSIONS = {".md", ".markdown", ".mdown", ".mkd", ".mdx"}
_LABEL = r"(?:\\.|[^\[\]\\]|\[[^\[\]]*\])*"
_DEST = r"(?:<(?P<angle>(?:\\.|[^<>\\])*)>|(?P<bare>(?:\\.|[^\s()\\]|\((?:\\.|[^()\\])*\))*))"
_TITLE = r"""(?:[ \t]+(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\((?:\\.|[^()\\])*\)))?"""
_INLINE = r"!?\[" + _LABEL + r"\]\([ \t]*" + _DEST + _TITLE + r"[ \t]*\)"
_INLINE_RE = re.compile(_INLINE)
_REFERENCE = r"!?\[(?P<text>" + _LABEL + r")\](?:\[(?P<id>(?:\\.|[^\[\]\\])*)\])?"
_LINK_RE = re.compile(_INLINE + "|" + _REFERENCE)
_DEFINITION = re.compile(r"^ {0,3}\[(?P<id>(?:\\.|[^\[\]\\])+)\]:[ \t]*" + _DEST + _TITLE + r"[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_INLINE_MARK = re.compile(r"<!--|`+")
_HTML_BLOCK = re.compile(r"^ {0,3}<!--")
_HEADING = re.compile(r"^ {0,3}#{1,6}(?:[ \t]|$)")
_QUOTE = re.compile(r" {0,3}>[ \t]?")


def _label_key(value):
    return " ".join(value.split()).casefold()


def document_context(text, lines):
    has_comments = "<!--" in text
    if has_comments or "]:" in text or (("](" in text or "][" in text) and ("`" in text or "~~~" in text)):
        return Definitions(lines, has_comments)
    return None


def _line_kinds(lines, has_comments):
    fence = ""
    block_comment = False
    paragraph = False
    depth = 0
    for line in lines:
        # A quote prefix is outside its contained HTML block or fence. A raw
        # block at the outer level, however, owns any quote marks in its body.
        offset = 0
        level = 0
        while (level < depth or not (fence or block_comment)) and (quote := _QUOTE.match(line, offset)):
            level += 1
            offset = quote.end()
        if level != depth:
            depth = level
            block_comment = paragraph = False
            fence = ""
        line = line[offset:]
        if has_comments and (block_comment or (not fence and _HTML_BLOCK.match(line))):
            # Markdown resumes on the next line after a type-2 HTML block.
            block_comment = "-->" not in line
            paragraph = False
            yield "comment"
            continue
        marker = _FENCE.match(line)
        if marker:
            delimiter, rest = marker.groups()
            if fence:
                if delimiter.startswith(fence) and not rest.strip():
                    fence = ""
            elif delimiter[0] == "~" or "`" not in rest:
                fence = delimiter
            paragraph = False
            yield "code"
        elif fence or (not paragraph and line.startswith(("    ", "\t"))):
            yield "code"
        elif _HEADING.match(line):
            paragraph = False
            yield "heading"
        else:
            previous = paragraph
            paragraph = bool(line.strip())
            yield ("text" if previous else "start") if paragraph else "blank"


def _escaped(text, offset):
    before = offset
    while before and text[before - 1] == "\\":
        before -= 1
    return (offset - before) % 2


def _inline_regions(lines, first, stop, comments, code_spans):
    """Map matched comments and code spans back to original source columns."""
    paragraph = "\n".join(lines[first:stop])
    starts = [0, *(match.end() for match in re.finditer("\n", paragraph))]
    marks = list(_INLINE_MARK.finditer(paragraph))
    last_close = paragraph.rfind("-->")
    # A matched code span owns its contents, including literal comment openers.
    closes = _tick_closures([m for m in marks if m[0][0] == "`"])
    skip = 0
    for m in marks:
        start = m.start()
        if start < skip or _escaped(paragraph, start):
            continue
        if m[0] != "<!--":
            skip = closes.get(start)
            if skip is None:
                skip = m.end()
                continue
            ranges = code_spans
        else:
            if last_close < m.end():
                continue
            close = paragraph.find("-->", m.end())
            skip = close + 3
            ranges = comments
        for index in range(bisect_right(starts, start) - 1, bisect_right(starts, skip - 1)):
            number = first + index + 1
            line = lines[number - 1]
            if ranges is code_spans and "[" not in line:
                continue
            bounds = max(0, start - starts[index]), min(len(line), skip - starts[index])
            ranges.setdefault(number, []).append(bounds)


class Definitions:
    """Collect the first definition for each label, including forward references."""

    def __init__(self, lines, has_comments=False):
        self.labels = {}
        self.definition_lines = set()
        self.code_lines = set()
        self.comments = {}
        self.code_spans = {}
        possible = []
        first = 0
        has_inline = False
        for index, kind in enumerate(_line_kinds(lines, has_comments)):
            number, line = index + 1, lines[index]
            if kind != "text":
                if has_inline:
                    _inline_regions(lines, first, index, self.comments, self.code_spans)
                    has_inline = False
                first = index if kind == "start" else index + 1
            if kind == "comment":
                self.comments[number] = [(0, len(line))]
            elif kind == "heading" and ("`" in line or "<!--" in line):
                _inline_regions(lines, index, index + 1, self.comments, self.code_spans)
            elif kind == "code":
                if "[" in line:
                    if "]:" in line and _DEFINITION.fullmatch(line.lstrip()):
                        self.definition_lines.add(number)
                    self.code_lines.add(number)
            elif kind in ("text", "start"):
                has_inline |= "`" in line or "<!--" in line
                if "]:" in line:
                    possible.append(number)
        if has_inline:
            _inline_regions(lines, first, len(lines), self.comments, self.code_spans)
        for number in possible:
            if number in self.comments:
                continue
            if not (match := _DEFINITION.fullmatch(lines[number - 1])):
                continue
            if any(left <= match.start("id") < right for left, right in self.code_spans.get(number, ())):
                self.definition_lines.add(number)
                continue
            group = "angle" if match["angle"] is not None else "bare"
            if group == "bare" and not match[group]:
                continue
            label = _label_key(match["id"])
            if label and len(match["id"]) <= 999:
                self.labels.setdefault(label, {"line": number, "column": match.start(group) + 1,
                                               "destination": match[group]})
                self.definition_lines.add(number)


def _tick_closures(ticks):
    next_by_length = {}
    closes = {}
    for tick in reversed(ticks):
        length = tick.end() - tick.start()
        closes[tick.start()] = next_by_length.get(length)
        next_by_length[length] = tick.end()
    return closes


def link_spans(line, number, definitions):
    """Yield (match bounds, literal position, literal, optional definition).

    A span with no literal shields a definition, code example or unresolved link
    from the less specific filename matcher.
    """
    if definitions and number in definitions.definition_lines:
        yield 0, len(line), 0, None, None
        return
    start = 0
    for left, right in definitions.comments.get(number, ()) if definitions else ():
        if start < left:
            yield from _visible_links(line, start, left, number, definitions)
        yield left, right, left, None, None
        start = right
    if start < len(line):
        yield from _visible_links(line, start, len(line), number, definitions)


def _visible_links(line, first, stop, number, definitions):
    code = iter(definitions.code_spans.get(number, ())) if definitions else iter(())
    code_span = next(code, None)
    block = line.startswith(("    ", "\t")) or (definitions and number in definitions.code_lines)
    pattern = _LINK_RE if definitions or "][" in line else _INLINE_RE
    for match in pattern.finditer(line, first, stop):
        start, end = match.span()
        while code_span and code_span[1] <= start:
            code_span = next(code, None)
        if block or (code_span and code_span[0] <= start) or _escaped(line, start):
            yield start, end, start, None, None
            continue
        group = "angle" if match["angle"] is not None else "bare"
        if match[group] is not None:
            yield start, end, match.start(group), match[group], None
            continue
        target = definitions.labels.get(_label_key(match["id"] or match["text"])) if definitions else None
        if target:
            yield start, end, start, match[0], target
        elif match["id"] is not None:
            yield start, end, start, None, None
