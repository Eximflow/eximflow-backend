"""Page rendering interface: a document's bytes in, PNG pages plus word boxes out (ADR 0029).

Vendor-free: the PDF library lives only in `pdfium.py`.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from typing import Protocol

from app.core.evidence import WordBox


class RenderError(Exception):
    """The file can't be rendered (corrupt, password-protected, too many pages). The message is
    safe to show the person who uploaded it."""


@dataclass(frozen=True, slots=True)
class RenderLimits:
    dpi: int = 150
    max_px: int = 5000  # longest side of a page image
    max_pages: int = 300


@dataclass(frozen=True, slots=True)
class RenderedPage:
    number: int  # 1-based
    png: bytes
    width: int
    height: int
    # Normalised to the image (0..1, top-left origin), reading order. Empty without a text layer.
    words: tuple[WordBox, ...] = ()

    @property
    def has_text_layer(self) -> bool:
        return bool(self.words)


class DocumentRenderer(Protocol):
    def render_pages(
        self, data: bytes, mime_type: str, limits: RenderLimits
    ) -> AsyncIterator[RenderedPage]:
        """Pages one at a time, so a long PDF is never held in memory as images all at once.
        Raises `RenderError` for files that can't be rendered."""
        ...

    # --- #285 document sets
    async def pdf_page_count(self, data: bytes) -> int:
        """Count pages without rasterising a PDF or waiting for preview rendering."""
        ...

    async def merge_pdfs(self, files: Sequence[bytes]) -> bytes:
        """One PDF holding every page of `files`, in order (ADR 0357). Raises `RenderError` for
        an empty list or a file that isn't a readable PDF."""
        ...

    # --- end #285
