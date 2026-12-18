"""PDFs and images read by AI into raw proposals (#687, ADR 0724).

Render → text layer, else OCR (when configured), else the page images (≤ 10) → one quarantined
reading (`onboarding_read` or `onboarding_read_vision`, low-cost first, one frontier escalation)
→ `reading.assemble`. The handler never writes: the dispatcher (#682) stores what it returns.

- AI not `on` for the workspace: no model call, `needs_manual`/`ai_off`; the pages are still
  returned so the rules-only company facts (#688) run.
- Budget: the call is made only when the batch's budget left covers the task's cost ceiling plus
  its escalation's ceiling; else `needs_manual`/`budget_reached`. Files read in parallel each check
  the budget they were handed, so a batch can overshoot its cap by at most the ceilings of the
  files in flight at that moment.
- The text sent is capped at `MAX_INPUT_CHARS` (pages in order; the cost ceilings are sized for
  it), so a long file costs what the ceilings allow and never more.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from dataclasses import replace

from app.ai.extraction.doc_type import detect_type
from app.ai.readers.base import ReaderInput, UntrustedText
from app.ai.readers.form_draft import MAX_VISION_PAGES, output_type_for
from app.ai.readers.onboarding import (
    OnboardingReader,
    OnboardingVisionReader,
    refs_of,
    text_input,
    vision_input,
)
from app.ai.router.router import RouterResult
from app.ai.schemas.form_draft import FormDraft
from app.clients.ocr.base import OcrError, OcrUnavailableError
from app.clients.rendering.base import RenderError, RenderLimits
from app.core.ai_features import AIFeature, AIMode
from app.core.evidence import WordBox
from app.core.exceptions import AIFeatureDisabledError
from app.core.onboarding_constants import FileReason, FileStatus
from app.services.onboarding.handlers import (
    FileHandler,
    FileJob,
    HandlerDeps,
    HandlerResult,
    PageText,
)
from app.services.onboarding.reading import assemble, read_paths

# The worst text input the task ceilings admit (#687 AC4).
MAX_INPUT_CHARS = 60_000


def page_text(words: Sequence[WordBox]) -> str:
    """Words in reading order, one line per text line."""
    lines: list[list[str]] = []
    current: int | None = None
    for w in words:
        if not lines or w.line != current:
            lines.append([])
            current = w.line
        lines[-1].append(w.text)
    return "\n".join(" ".join(line) for line in lines)


_OCR_BANK = re.compile(r"\b(?:[i1l]ban|a/c|acct|bank account|account (?:no|number))\b", re.I)


def _ocr_for_reader(text: str) -> str:
    """Keep an OCR-damaged bank identifier out of model input even if its checksum fails."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        match = _OCR_BANK.search(line)
        if not match:
            continue
        lines[i] = "[BANK DETAILS REDACTED]"
        # An account can continue below its label or wrap between digit groups.
        for j in range(i + 1, len(lines)):
            if not lines[j].strip():
                continue
            if not re.fullmatch(r"[A-Za-z0-9 .:/-]+", lines[j]) or not re.search(
                r"\d{3}", lines[j]
            ):
                break
            lines[j] = "[BANK DETAILS REDACTED]"
    return "\n".join(lines)


def _capped(pages: Sequence[PageText]) -> list[PageText]:
    """The pages with text, in order, within `MAX_INPUT_CHARS` (the last one cut to fit)."""
    out: list[PageText] = []
    left = MAX_INPUT_CHARS
    for p in pages:
        if not p.text.strip():
            continue
        if left <= 0:
            break
        text = (p.text if p.has_text_layer else _ocr_for_reader(p.text))[:left]
        out.append(PageText(p.number, text, p.has_text_layer))
        left -= len(text)
    return out


def _run_ids(result: RouterResult[FormDraft]) -> tuple[uuid.UUID, ...]:
    if result.escalation is not None:
        return (result.escalation.low_cost_run.id, result.escalation.frontier_run.id)
    return (result.run.id,)


def build_document_handler(deps: HandlerDeps) -> FileHandler:
    """Reads a PDF or image file into raw proposals (see the module docstring)."""
    settings = deps.settings
    text_reader = OnboardingReader(deps.router)
    vision_reader = OnboardingVisionReader(deps.router)
    limits = RenderLimits(
        dpi=settings.document_render_dpi,
        max_px=settings.document_render_max_px,
        max_pages=settings.document_max_pages,
    )

    async def ocr_pages(images: Sequence[tuple[int, bytes]]) -> list[PageText]:
        """OCR words per kept page image (as `AIDraftService._ocr_blocks`)."""
        out: list[PageText] = []
        ocr = deps.ocr
        for number, png in images:
            if ocr is None:
                break
            try:
                page = await ocr.recognize(png, languages=settings.ocr_languages)
            except OcrUnavailableError:
                ocr = None  # not again for every page
                continue
            except OcrError:
                continue
            text = page_text(page.word_boxes)
            if text.strip():
                out.append(PageText(number, text, has_text_layer=False))
        return out

    def budget_reached(job: FileJob, task: str) -> bool:
        spec = deps.router.config.task(task)
        needed = spec.cost_ceiling_usd
        if spec.escalation is not None:
            needed += spec.escalation.cost_ceiling_usd
        return job.budget_left_usd < needed

    async def handle(job: FileJob) -> HandlerResult:
        pages: list[PageText] = []
        images: list[tuple[int, bytes]] = []
        try:
            async for rendered in deps.renderer.render_pages(job.data, job.mime_type, limits):
                pages.append(
                    PageText(rendered.number, page_text(rendered.words), rendered.has_text_layer)
                )
                if len(images) < MAX_VISION_PAGES:
                    images.append((rendered.number, rendered.png))
        except RenderError:
            return HandlerResult(status=FileStatus.FAILED, reason=FileReason.RENDER_FAILED)
        page_count = len(pages)
        if not any(p.text.strip() for p in pages):
            ocr = await ocr_pages(images)
            if ocr:
                pages = ocr
        text_pages = _capped(pages)
        found = tuple(pages)

        def manual(reason: FileReason) -> HandlerResult:
            return HandlerResult(
                status=FileStatus.NEEDS_MANUAL, reason=reason, pages=found, page_count=page_count
            )

        if await deps.features.mode(job.ctx, AIFeature.ONBOARDING_IMPORT) is not AIMode.ON:
            return manual(FileReason.AI_OFF)
        file_id = str(job.file_id)
        data: ReaderInput
        if text_pages:
            reader: OnboardingReader = text_reader
            data = text_input(file_id, text_pages)
        elif images:
            reader = vision_reader
            data = vision_input(file_id, images)
        else:
            return manual(FileReason.NO_TEXT)
        if budget_reached(job, reader.task):
            return manual(FileReason.BUDGET_REACHED)

        refs = refs_of(data)
        names = ", ".join(n for n in job.company_names if n) or "the company"
        try:
            result = await reader.read_document(
                job.ctx,
                data,
                output_type=output_type_for(read_paths(), refs),
                prompt_vars={"company_names": names, "home_country": job.home_country},
                node=reader.task,
            )
        except AIFeatureDisabledError:  # switched off since the check above
            return manual(FileReason.AI_OFF)
        run_ids = _run_ids(result)
        if not result.ok or result.output is None:
            return HandlerResult(
                status=FileStatus.FAILED,
                reason=FileReason.READ_FAILED,
                pages=found,
                page_count=page_count,
                ai_run_ids=run_ids,
                cost_usd=result.cost_usd,
            )
        vision = reader is vision_reader
        # Vision: only the offered refs count (a quote must name one of them).
        blocks = {
            item.ref: item.text if isinstance(item, UntrustedText) else ""
            for item in data.items
            if item.ref is not None
        }
        proposals, facts = assemble(
            result.output,
            blocks=blocks,
            vision=vision,
            company_names=job.company_names,
            home_country=job.home_country,
        )
        if facts.doc_type is None and pages:
            detected = detect_type(pages[0].text.splitlines()).best
            if detected is not None:
                facts = replace(facts, doc_type=detected)
        return HandlerResult(
            status=FileStatus.READ,
            proposals=tuple(proposals),
            facts=facts,
            pages=found,
            page_count=page_count,
            ai_run_ids=run_ids,
            cost_usd=result.cost_usd,
        )

    return handle
