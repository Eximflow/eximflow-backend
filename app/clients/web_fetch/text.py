"""The readable text of a fetched page, for diffs and quote checks (#169).

HTML and XML: text nodes, one block per line, scripts and styles dropped. PDF: the text layer of
each page (pdfium). JSON: the document as received. Whitespace inside a line is collapsed and
blank lines dropped, so the same page gives the same text whatever its markup layout."""

from __future__ import annotations

import re
from html.parser import HTMLParser

import pypdfium2 as pdfium

from app.clients.rendering.pdfium import serialized_pdf
from app.clients.web_fetch.base import ContentKind

_SPACES = re.compile(r"\s+")
_BLOCK_TAGS = frozenset(
    {
        "p", "div", "br", "li", "ul", "ol", "tr", "td", "th", "table", "h1", "h2", "h3", "h4",
        "h5", "h6", "section", "article", "header", "footer", "title", "item", "entry",
        "description", "summary", "dt", "dd", "pre", "blockquote",
    }
)  # fmt: skip
_SKIP_TAGS = frozenset({"script", "style", "noscript", "template"})


class _TextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIP_TAGS:
            self._skip += 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP_TAGS and self._skip:
            self._skip -= 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def normalise_lines(text: str) -> list[str]:
    """Lines with whitespace collapsed, blank lines dropped."""
    out = []
    for raw in text.splitlines():
        line = _SPACES.sub(" ", raw).strip()
        if line:
            out.append(line)
    return out


def _decode(body: bytes, charset: str | None) -> str:
    try:
        return body.decode(charset or "utf-8", errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


@serialized_pdf
def _pdf_text(body: bytes) -> str:
    try:
        doc = pdfium.PdfDocument(body)
    except pdfium.PdfiumError:
        return ""
    try:
        pages = []
        for index in range(len(doc)):
            page = doc[index]
            textpage = page.get_textpage()
            pages.append(textpage.get_text_range())
            textpage.close()
            page.close()
        return "\n".join(pages)
    finally:
        doc.close()


def page_text(kind: ContentKind, body: bytes, charset: str | None = None) -> str:
    """The page's text, one line per block (see the module docstring)."""
    if kind is ContentKind.PDF:
        raw = _pdf_text(body)
    elif kind in (ContentKind.HTML, ContentKind.XML):
        parser = _TextParser()
        parser.feed(_decode(body, charset))
        parser.close()
        raw = "".join(parser.parts)
    else:
        raw = _decode(body, charset)
    return "\n".join(normalise_lines(raw))
