"""Source spans of inline and file-scoped Markdown reference links."""

import re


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
_TICKS = re.compile(r"`+")


def _label_key(value):
    return " ".join(value.split()).casefold()


def document_context(text, lines):
    if "]:" in text or (("](" in text or "][" in text) and ("```" in text or "~~~" in text)):
        return Definitions(lines)
    return None


class Definitions:
    """Collect the first definition for each label, including forward references."""

    def __init__(self, lines):
        self.labels = {}
        self.definition_lines = set()
        self.code_lines = set()
        fence = ""
        for number, line in enumerate(lines, 1):
            marker = _FENCE.match(line)
            if marker:
                delimiter, rest = marker.groups()
                if fence:
                    if delimiter.startswith(fence) and not rest.strip():
                        fence = ""
                elif delimiter[0] == "~" or "`" not in rest:
                    fence = delimiter
                self.code_lines.add(number)
                continue
            if "[" not in line:
                continue
            if fence or line.startswith(("    ", "\t")):
                if "]:" in line and _DEFINITION.fullmatch(line.lstrip()):
                    self.definition_lines.add(number)
                self.code_lines.add(number)
                continue
            if "]:" not in line or not (match := _DEFINITION.fullmatch(line)):
                continue
            group = "angle" if match["angle"] is not None else "bare"
            if group == "bare" and not match[group]:
                continue
            label = _label_key(match["id"])
            if label and len(match["id"]) <= 999:
                self.labels.setdefault(label, {"line": number, "column": match.start(group) + 1,
                                               "destination": match[group]})
                self.definition_lines.add(number)


def _code_spans(line):
    ticks = list(_TICKS.finditer(line))
    next_by_length = {}
    closes = {}
    for tick in reversed(ticks):
        length = tick.end() - tick.start()
        closes[tick.start()] = next_by_length.get(length)
        next_by_length[length] = tick.end()
    previous_end = 0
    for tick in ticks:
        if tick.start() >= previous_end and closes[tick.start()] is not None:
            previous_end = closes[tick.start()]
            yield tick.start(), previous_end


def link_spans(line, number, definitions):
    """Yield (match bounds, literal position, literal, optional definition).

    A span with no literal shields a definition, code example or unresolved link
    from the less specific filename matcher.
    """
    if definitions and number in definitions.definition_lines:
        yield 0, len(line), 0, None, None
        return
    code = iter(_code_spans(line)) if "`" in line else iter(())
    code_span = next(code, None)
    block = line.startswith(("    ", "\t")) or (definitions and number in definitions.code_lines)
    pattern = _LINK_RE if definitions or "][" in line else _INLINE_RE
    for match in pattern.finditer(line):
        start, end = match.span()
        while code_span and code_span[1] <= start:
            code_span = next(code, None)
        before = start
        while before and line[before - 1] == "\\":
            before -= 1
        if block or (code_span and code_span[0] <= start) or (start - before) % 2:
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
