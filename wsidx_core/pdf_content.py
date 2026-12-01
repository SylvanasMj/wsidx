"""Optional PDF text-layer extraction using the installed pypdf package."""

from io import BytesIO


REVISION = 1


def extract(data, extension, limit):
    from pypdf import PdfReader

    reader = PdfReader(BytesIO(data), strict=True)
    if reader.is_encrypted:
        return None, "password-required"
    pages = []
    remaining = limit
    for page in reader.pages:
        text = page.extract_text() or ""
        remaining -= len(text) + 1
        if remaining < 0:
            raise OverflowError("Extracted text exceeds the read budget")
        pages.append(text)
    output = "\n".join(pages)
    return output, "read" if output.strip() else "no-text-layer"
