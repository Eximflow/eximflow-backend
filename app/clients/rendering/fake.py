"""Scripted renderer for tests and local runs without the real one."""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator, Mapping, Sequence

from app.clients.rendering.base import RenderedPage, RenderError, RenderLimits
from app.core.evidence import WordBox

# A valid 1x1 white PNG.
BLANK_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4//8/AAX+Av4N70a4AAAAAElFTkSuQmCC"
)
BROKEN_MARKER = b"FAKE-UNRENDERABLE"


class FakeRenderer:
    def __init__(
        self, pages: int = 1, words: Mapping[int, Sequence[WordBox]] | None = None
    ) -> None:
        self.pages = pages
        self.words = dict(words or {})
        self.calls = 0

    async def render_pages(
        self, data: bytes, mime_type: str, limits: RenderLimits
    ) -> AsyncIterator[RenderedPage]:
        self.calls += 1
        if BROKEN_MARKER in data:
            raise RenderError(
                "We couldn't read this file. It may be damaged; try exporting it again."
            )
        if self.pages > limits.max_pages:
            raise RenderError(f"This file has {self.pages} pages; the limit is {limits.max_pages}.")
        for number in range(1, self.pages + 1):
            yield RenderedPage(number, BLANK_PNG, 1, 1, tuple(self.words.get(number, ())))

    # --- #285 document sets
    async def pdf_page_count(self, data: bytes) -> int:
        if BROKEN_MARKER in data or not data.startswith(_PDF_HEADER):
            raise RenderError(
                "We couldn't read this file. It may be damaged; try exporting it again."
            )
        return self.pages

    async def merge_pdfs(self, files: Sequence[bytes]) -> bytes:
        """The files joined in order behind a marker, so a test can see what went in and in which
        order (`split_merged` takes them apart again). Like the PDFium adapter it refuses input
        that isn't a PDF (no `%PDF` header; it can't count pages, so a zero-page PDF passes), and
        its output starts with a PDF header, so what a merge stores sniffs as a PDF."""
        if not files:
            raise RenderError(_NOTHING_TO_MERGE)
        if any(BROKEN_MARKER in f or not f.startswith(_PDF_HEADER) for f in files):
            raise RenderError(
                "We couldn't read this file. It may be damaged; try exporting it again."
            )
        return MERGED_MARKER + MERGED_SEPARATOR.join(files)

    # --- end #285


# --- #285 document sets
# A PDF header and a PDF comment line: sniffers see a PDF, `split_merged` sees the parts.
MERGED_MARKER = b"%PDF-1.7\n%FAKE-MERGED\n"
_PDF_HEADER = b"%PDF"
MERGED_SEPARATOR = b"\nFAKE-NEXT-FILE\n"
_NOTHING_TO_MERGE = "There is nothing to merge."


def split_merged(data: bytes) -> list[bytes]:
    """The files a fake merge joined, in order."""
    if not data.startswith(MERGED_MARKER):
        raise ValueError("not a fake merge")
    return data[len(MERGED_MARKER) :].split(MERGED_SEPARATOR)


# --- end #285
