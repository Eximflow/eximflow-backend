"""Renderer on pypdfium2 (PDFium, BSD-3 / Apache-2.0) and Pillow (MIT-CMU), ADR 0029.

PDF pages are rasterised to PNG and their text layer read as word boxes. PNG, JPEG and TIFF
images become pages as they are (EXIF orientation applied, one page per TIFF frame).

PDFium calls across all documents share one process lock, including text extraction.

Verified against pypdfium2 5.15.2 (2026-12-01): `PdfDocument(bytes)`, `len(doc)`, `doc[i]`,
`page.get_size()` (rotated size), `page.get_rotation()`, `page.get_cropbox()` (unrotated),
`page.render(scale=...)`, `bitmap.to_pil()`, `page.get_textpage()`, `textpage.count_chars()`,
`textpage.get_text_range()`, `textpage.get_charbox(i)` -> (left, bottom, right, top) in unrotated
PDF points; `PdfiumError` on load failures.
"""

from __future__ import annotations

import asyncio
import io
import warnings
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from dataclasses import dataclass
from functools import wraps
from threading import RLock

import pypdfium2 as pdfium
from PIL import Image, ImageOps, ImageSequence, UnidentifiedImageError

from app.clients.rendering.base import RenderedPage, RenderError, RenderLimits
from app.core.evidence import WordBox
from app.core.files import IMAGE_MIME_TYPES, PDF

# Anything above this many pixels in an uploaded image is refused as a decompression bomb.
MAX_IMAGE_PIXELS = 100_000_000
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS

_UNREADABLE = "We couldn't read this file. It may be damaged; try exporting it again."
_PASSWORD_PROTECTED = "This PDF is password-protected. Upload a copy without a password."  # noqa: S105
_EMPTY = "This file has no pages."
# PDFium marks generated line-end hyphens with these code points.
_HYPHENS = {"\ufffe": "-", "\x02": "-"}


_PDF_LOCK = RLock()


def serialized_pdf[**P, T](fn: Callable[P, T]) -> Callable[P, T]:
    @wraps(fn)
    def guarded(*args: P.args, **kwargs: P.kwargs) -> T:
        with _PDF_LOCK:
            return fn(*args, **kwargs)

    return guarded


@serialized_pdf
def _count(doc: pdfium.PdfDocument) -> int:
    return len(doc)


@serialized_pdf
def _close(doc: pdfium.PdfDocument) -> None:
    doc.close()


def _too_many(count: int, limit: int) -> RenderError:
    return RenderError(f"This file has {count} pages; the limit is {limit}.")


# ---------------------------------------------------------------- PDF


@serialized_pdf
def _open_pdf(data: bytes) -> pdfium.PdfDocument:
    try:
        return pdfium.PdfDocument(data)
    except pdfium.PdfiumError as exc:
        raise RenderError(
            _PASSWORD_PROTECTED if "password" in str(exc).lower() else _UNREADABLE
        ) from exc


@dataclass(slots=True)
class _Word:
    text: str
    left: float
    bottom: float
    right: float
    top: float
    line: int


def _clamp(value: float) -> float:
    return min(max(value, 0.0), 1.0)


class _Geometry:
    """Unrotated PDF points (origin bottom-left of the crop box) -> image fractions (top-left)."""

    def __init__(self, page: pdfium.PdfPage) -> None:
        left, bottom, right, top = page.get_cropbox()
        self.left, self.bottom = left, bottom
        self.w0, self.h0 = right - left, top - bottom
        self.rotation = page.get_rotation() % 360
        self.width, self.height = page.get_size()

    def _point(self, x: float, y: float) -> tuple[float, float]:
        x, y = x - self.left, y - self.bottom
        match self.rotation:
            case 90:
                return y, x
            case 180:
                return self.w0 - x, y
            case 270:
                return self.h0 - y, self.w0 - x
            case _:
                return x, self.h0 - y

    def box(self, word: _Word) -> tuple[float, float, float, float]:
        ax, ay = self._point(word.left, word.bottom)
        bx, by = self._point(word.right, word.top)
        x0, x1 = sorted((ax / self.width, bx / self.width))
        y0, y1 = sorted((ay / self.height, by / self.height))
        return _clamp(x0), _clamp(y0), _clamp(x1), _clamp(y1)


def _chars(textpage: pdfium.PdfTextPage) -> Iterator[tuple[str, tuple[float, float, float, float]]]:
    count = textpage.count_chars()
    full = textpage.get_text_range()
    per_char = len(full) == count
    for i in range(count):
        ch = full[i] if per_char else textpage.get_text_range(i, 1)
        yield _HYPHENS.get(ch, ch), textpage.get_charbox(i, loose=True)


def _group_words(textpage: pdfium.PdfTextPage) -> list[_Word]:
    """Characters into words: split on whitespace, line breaks, a jump to a new baseline, or a
    horizontal gap wider than a quarter of the glyph height (table columns often have no space
    character between them)."""
    words: list[_Word] = []
    current: _Word | None = None
    line = 0
    pending_break = False

    def flush() -> None:
        nonlocal current
        if current is not None and current.text.strip():
            words.append(current)
        current = None

    for ch, (left, bottom, right, top) in _chars(textpage):
        if ch in "\r\n":
            flush()
            pending_break = True
            continue
        if not ch or ch.isspace():
            flush()
            continue
        degenerate = right <= left and top <= bottom
        if current is not None and not degenerate:
            height = max(current.top - current.bottom, top - bottom, 1.0)
            centre_shift = abs((top + bottom) / 2 - (current.top + current.bottom) / 2)
            if centre_shift > 0.6 * height:
                flush()
                pending_break = True
            elif left - current.right > max(0.25 * height, 1.0) or left < current.left - height:
                flush()
        if current is None:
            if pending_break and words:
                line += 1
            pending_break = False
            current = _Word(ch, left, bottom, right, top, line)
            continue
        current.text += ch
        if not degenerate:
            current.left = min(current.left, left)
            current.bottom = min(current.bottom, bottom)
            current.right = max(current.right, right)
            current.top = max(current.top, top)
    flush()
    return words


@serialized_pdf
def _render_pdf_page(doc: pdfium.PdfDocument, index: int, limits: RenderLimits) -> RenderedPage:
    page = doc[index]
    textpage = page.get_textpage()
    try:
        geometry = _Geometry(page)
        longest = max(geometry.width, geometry.height, 1.0)
        scale = min(limits.dpi / 72, limits.max_px / longest)
        image = page.render(scale=scale).to_pil()
        words = tuple(
            WordBox(w.text, *geometry.box(w), line=w.line) for w in _group_words(textpage)
        )
        return RenderedPage(index + 1, _png(image), image.width, image.height, words)
    finally:
        textpage.close()
        page.close()


# ---------------------------------------------------------------- images


def _png(image: Image.Image) -> bytes:
    out = io.BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


def _render_images(data: bytes, limits: RenderLimits) -> list[RenderedPage]:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            source = Image.open(io.BytesIO(data))
            frames = getattr(source, "n_frames", 1)
            if frames > limits.max_pages:
                raise _too_many(frames, limits.max_pages)
            pages: list[RenderedPage] = []
            for number, frame in enumerate(ImageSequence.Iterator(source), start=1):
                image = ImageOps.exif_transpose(frame.copy())
                if image.mode not in ("RGB", "L"):
                    image = image.convert("RGB")
                image.thumbnail((limits.max_px, limits.max_px))
                pages.append(RenderedPage(number, _png(image), image.width, image.height))
            return pages
    except RenderError:
        raise
    except (
        UnidentifiedImageError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
        OSError,
        ValueError,
    ) as exc:
        raise RenderError(_UNREADABLE) from exc


# ---------------------------------------------------------------- port


class PdfiumRenderer:
    async def render_pages(
        self, data: bytes, mime_type: str, limits: RenderLimits
    ) -> AsyncIterator[RenderedPage]:
        if mime_type in IMAGE_MIME_TYPES:
            for page in await asyncio.to_thread(_render_images, data, limits):
                yield page
            return
        if mime_type != PDF:
            raise RenderError(_UNREADABLE)
        doc = await asyncio.to_thread(_open_pdf, data)
        try:
            count = await asyncio.to_thread(_count, doc)
            if count == 0:
                raise RenderError(_EMPTY)
            if count > limits.max_pages:
                raise _too_many(count, limits.max_pages)
            for index in range(count):
                try:
                    yield await asyncio.to_thread(_render_pdf_page, doc, index, limits)
                except pdfium.PdfiumError as exc:
                    raise RenderError(_UNREADABLE) from exc
        finally:
            await asyncio.to_thread(_close, doc)

    # --- #285 document sets
    async def pdf_page_count(self, data: bytes) -> int:
        return await asyncio.to_thread(_pdf_page_count, data)

    async def merge_pdfs(self, files: Sequence[bytes]) -> bytes:
        """Every page of every file, in order, in one new PDF (ADR 0357). Pages are imported
        whole (`FPDF_ImportPagesByIndex`), so text layers and vector content stay as they were.

        Verified against pypdfium2 5.15.2 (2026-12-04): `PdfDocument.new()`,
        `dest.import_pages(src, pages=None, index=None)` appends all of `src`'s pages and raises
        `PdfiumError` on failure, `dest.save(buffer)`. The sources stay open until the result is
        saved."""
        if not files:
            raise RenderError(_NOTHING_TO_MERGE)
        return await asyncio.to_thread(_merge_pdfs, list(files))


_NOTHING_TO_MERGE = "There is nothing to merge."


@serialized_pdf
def _pdf_page_count(data: bytes) -> int:
    source = _open_pdf(data)
    try:
        count = len(source)
        if not count:
            raise RenderError(_EMPTY)
        return count
    finally:
        source.close()


@serialized_pdf
def _merge_pdfs(files: list[bytes]) -> bytes:
    merged = pdfium.PdfDocument.new()
    sources: list[pdfium.PdfDocument] = []
    try:
        for data in files:
            source = _open_pdf(data)
            sources.append(source)
            if len(source) == 0:
                raise RenderError(_EMPTY)
            merged.import_pages(source)
        out = io.BytesIO()
        merged.save(out)
        return out.getvalue()
    except pdfium.PdfiumError as exc:
        raise RenderError(_UNREADABLE) from exc
    finally:
        merged.close()
        for source in sources:
            source.close()


# --- end #285
