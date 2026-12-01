"""Read visible paragraph and cell text from bounded Open XML documents."""

import io
import re
import xml.etree.ElementTree as ET
from zipfile import ZipFile


REVISION = 1
SUPPLEMENTAL_WORD_PART = re.compile(r"word/(?:header\d+|footer\d+|footnotes|endnotes)\.xml")
WORKSHEET_PART = re.compile(r"xl/worksheets/[^/]+\.xml")
SLIDE_PART = re.compile(r"ppt/slides/slide\d+\.xml")


def _text_of(element):
    pieces = []
    for node in element.iter():
        tag = node.tag.rsplit("}", 1)[-1]
        if tag == "t":
            pieces.append(node.text or "")
        elif tag == "tab":
            pieces.append("\t")
        elif tag in ("br", "cr"):
            pieces.append("\n")
    return "".join(pieces)


def extract(data, extension, limit):
    lines = []
    remaining_text = limit
    remaining_xml = limit
    missing_value = False
    with ZipFile(io.BytesIO(data)) as archive:
        names = set(archive.namelist())

        def xml(name):
            nonlocal remaining_xml
            info = archive.getinfo(name)
            if info.file_size > remaining_xml:
                raise OverflowError("Open XML parts exceed the read budget")
            with archive.open(info) as handle:
                raw = handle.read(remaining_xml + 1)
            remaining_xml -= len(raw)
            if remaining_xml < 0:
                raise OverflowError("Open XML parts exceed the read budget")
            # Open XML parts do not need DTDs or XML entities.
            declaration = raw.replace(b"\0", b"")
            if b"<!DOCTYPE" in declaration or b"<!ENTITY" in declaration:
                raise ValueError("Unsupported XML declaration")
            return ET.fromstring(raw)

        def add(line):
            nonlocal remaining_text
            if line.strip():
                remaining_text -= len(line) + 1
                if remaining_text < 0:
                    raise OverflowError("Extracted text exceeds the read budget")
                lines.append(line)

        if extension == ".xlsx":
            if "xl/workbook.xml" not in names:
                raise ValueError("Workbook part missing")
            shared_part = "xl/sharedStrings.xml"
            shared = ([_text_of(item) for item in xml(shared_part).findall("{*}si")]
                      if shared_part in names else [])
            for part in sorted(name for name in names if WORKSHEET_PART.fullmatch(name)):
                for row in xml(part).iterfind(".//{*}row"):
                    values = []
                    for cell in row.findall("{*}c"):
                        stored = cell.findtext("{*}v", default="")
                        cell_type = cell.get("t")
                        if cell_type == "s":
                            try:
                                shared_index = int(stored)
                                if shared_index < 0:
                                    raise ValueError("Negative shared-string index")
                                stored = shared[shared_index]
                            except (ValueError, IndexError):
                                missing_value = True
                                stored = ""
                        elif cell_type == "inlineStr":
                            stored = _text_of(cell)
                        if stored:
                            values.append(stored)
                    add("\t".join(values))
        else:
            if extension == ".docx":
                parts = ["word/document.xml"]
                parts.extend(sorted(name for name in names if SUPPLEMENTAL_WORD_PART.fullmatch(name)))
            else:
                if "ppt/presentation.xml" not in names:
                    raise ValueError("Presentation part missing")
                parts = sorted(name for name in names if SLIDE_PART.fullmatch(name))
            for part in parts:
                for paragraph in xml(part).iterfind(".//{*}p"):
                    add(_text_of(paragraph))
    text = "\n".join(lines)
    return text, "partial" if missing_value else ("read" if text else "empty")
