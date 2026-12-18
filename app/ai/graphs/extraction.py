"""ExtractionGraph — a document into canonical fields ("Document reading", BUILD_PROMPT §8.2).

load → identify_type → read_text → extract → locate_evidence → validate → second_opinion → score
→ write → trigger_check. Each node is plain code around at most one reader call:

1. **identify_type**: the type the uploader chose; else deterministic title/keyword features; else
   the `document_type` reader (decide tier). Unknown or unsure types end the run for a person.
2. **read_text**: the PDF text layer's words; scanned pages go through OCR (words + boxes, saved on
   the page so evidence boxes work); with no words anywhere, a vision model reads the page images.
3. **extract**: the reader returns value + verbatim quote + page per field (tables as rows).
4. **locate_evidence**: the quote is matched against the page's words (`app.core.evidence`). A quote
   that isn't on any page gets no box — boxes are never invented and never taken from a model.
5. **validate**: normalisers and `app.validators` (check digits, HS, UN numbers, dates, money,
   units, LOCODEs) plus cross-field arithmetic.
6. **second_opinion**: high-stakes fields that would not auto-accept, and fields a validator
   rejected, are read again by a different model family; agreement raises confidence,
   disagreement (or no second reading) forces review.
7. **score**: `app.ai.confidence.combine` over the signals; auto-accept only at or above the stored
   per-field-type threshold with every guard passed. No threshold means review (ADR 0031).
8. **write**: through `DocumentFieldService.write_extracted` (via the ports), then the shipment's
   CheckGraph is triggered.

Document text is untrusted: it reaches models only inside reader data blocks, and nothing in it
selects a node, a recipient or a status. The workflow persists nothing itself; every side effect
goes through `ExtractionPorts`, implemented by the extraction service.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from app.ai.confidence import ConfidenceSignals, combine
from app.ai.extraction.doc_type import detect_type, same_family
from app.ai.extraction.registry import PAYMENT_TYPES, ROW_TABLES, FieldRegistry
from app.ai.extraction.validation import check_value, comparable, cross_field_issues
from app.ai.graphs.machine import END, StateMachine, always
from app.ai.readers.base import Reader, ReaderInput, UntrustedContent, UntrustedImage, UntrustedText
from app.ai.router.router import RouterResult
from app.ai.schemas.document_extraction import DocumentReading, DocumentTypeGuess, FieldReading
from app.clients.ocr.base import OcrEngine, OcrError, OcrPage, OcrUnavailableError
from app.core.constants import AIRunStatus
from app.core.document_constants import (
    OTHER_DOCUMENT_TYPE,
    DocumentSource,
    EvidenceSource,
    FieldStatus,
)
from app.core.evidence import WordBox, find_evidence
from app.core.extraction_constants import (
    ExtractionStatus,
    ReviewReason,
    SecondOpinion,
    TextMode,
    TypeMethod,
)
from app.core.tenancy import TenantContext
from app.schemas.document import ExtractedEvidenceIn, ExtractedFieldIn, ExtractionWriteResult

WORKFLOW = "extraction"
MAX_VISION_PAGES = 10
FIRST_PAGE_LINES = 40
# Evidence quality (0..1) for the confidence score: where the quote was found and how.
EVIDENCE_TEXT = 1.0
EVIDENCE_UNALIGNED = 0.3
EVIDENCE_NONE = 0.0


# ---------------------------------------------------------------- inputs the ports provide


class PageInput(BaseModel):
    model_config = ConfigDict(frozen=True)

    page_number: int
    image_key: str
    has_text_layer: bool
    has_words: bool  # text layer words, or OCR words saved by an earlier run


class DocumentSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True)

    document_id: uuid.UUID
    document_type_code: str
    source: DocumentSource
    shipment_id: uuid.UUID | None
    render_ready: bool
    pages: list[PageInput]


@dataclass(frozen=True, slots=True)
class PageWords:
    words: list[WordBox]
    source: EvidenceSource
    confidences: list[float] | None = None  # per word, OCR only


class ExtractionPorts(Protocol):
    async def load_document(self, document_id: uuid.UUID) -> DocumentSnapshot | None: ...

    async def page_words(self, document_id: uuid.UUID, page_number: int) -> PageWords: ...

    async def page_image(self, image_key: str) -> bytes: ...

    async def save_ocr_words(
        self, document_id: uuid.UUID, page_number: int, page: OcrPage
    ) -> None: ...

    async def thresholds(self, field_keys: Sequence[str]) -> dict[str, Decimal]: ...

    async def write_fields(
        self, document_id: uuid.UUID, items: list[ExtractedFieldIn]
    ) -> ExtractionWriteResult: ...

    async def trigger_check(self, shipment_id: uuid.UUID, document_id: uuid.UUID) -> None: ...


@dataclass(frozen=True, slots=True)
class ExtractionReaders:
    document_type: Reader[DocumentTypeGuess]
    fields: Reader[DocumentReading]
    payment_fields: Reader[DocumentReading]
    vision_fields: Reader[DocumentReading]
    second_opinion: Reader[DocumentReading]


@dataclass(frozen=True, slots=True)
class ExtractionSettings:
    ocr_languages: str = "eng"
    min_type_confidence: float = 0.7
    second_opinion: bool = True


# ---------------------------------------------------------------- state


class PageText(BaseModel):
    page_number: int
    source: TextMode
    text: str = ""
    word_count: int = 0


class FieldSignals(BaseModel):
    """One extracted value and every signal that decided its status (GET /extraction)."""

    key: str
    row: int | None = None
    value: str
    quote: str
    page: int
    model: str
    provider: str | None = None
    prompt_version: str
    ai_run_id: uuid.UUID | None = None
    model_confidence: float
    evidence_source: EvidenceSource = EvidenceSource.TEXT
    evidence_page: int | None = None
    evidence_found: bool = False
    evidence_aligned: bool = False
    evidence_quality: float = 0.0
    normalized: JsonValue = None
    validator_passed: bool | None = None
    validator_issues: list[str] = Field(default_factory=list)
    second_opinion: SecondOpinion | None = None
    second_opinion_value: str | None = None
    score: float | None = None
    threshold: float | None = None
    status: FieldStatus | None = None
    review_reasons: list[ReviewReason] = Field(default_factory=list)

    @property
    def ident(self) -> tuple[str, int | None]:
        return (self.key, self.row)


class ExtractionState(BaseModel):
    run_id: uuid.UUID
    document_id: uuid.UUID
    shipment_id: uuid.UUID | None = None
    declared_type: str = OTHER_DOCUMENT_TYPE
    document_type: str | None = None
    type_method: TypeMethod | None = None
    type_confidence: float | None = None
    type_conflict: bool = False
    detected_type: str | None = None
    text_mode: TextMode | None = None
    pages: list[PageText] = Field(default_factory=list)
    fields: list[FieldSignals] = Field(default_factory=list)
    dropped: list[str] = Field(default_factory=list)  # returned keys outside the registry
    instructions_detected: bool = False
    first_provider: str | None = None
    ai_run_ids: list[uuid.UUID] = Field(default_factory=list)
    cost_usd: Decimal = Decimal(0)
    status: ExtractionStatus = ExtractionStatus.RUNNING
    reason: str | None = None
    retry_after_s: float | None = None
    written: ExtractionWriteResult | None = None
    check_triggered: bool = False

    @property
    def finished(self) -> bool:
        return self.status is not ExtractionStatus.RUNNING


# ---------------------------------------------------------------- the graph


class ExtractionGraph:
    """One instance per run: it caches page words and images between nodes."""

    def __init__(
        self,
        ctx: TenantContext,
        ports: ExtractionPorts,
        readers: ExtractionReaders,
        registry: FieldRegistry,
        *,
        ocr: OcrEngine | None,
        settings: ExtractionSettings | None = None,
    ) -> None:
        self._ctx = ctx
        self._ports = ports
        self._readers = readers
        self._registry = registry
        self._ocr = ocr
        self._settings = settings or ExtractionSettings()
        self._doc: DocumentSnapshot | None = None
        self._words: dict[int, PageWords] = {}
        self._images: dict[int, bytes] = {}
        self.machine: StateMachine[ExtractionState] = StateMachine(
            name="ExtractionGraph",
            start="load",
            nodes={
                "load": self.load,
                "identify_type": self.identify_type,
                "read_text": self.read_text,
                "extract": self.extract,
                "locate_evidence": self.locate_evidence,
                "validate": self.validate,
                "second_opinion": self.second_opinion,
                "score": self.score,
                "write": self.write,
                "trigger_check": self.trigger_check,
            },
            routes={
                "load": _unless_finished("identify_type"),
                "identify_type": _unless_finished("read_text"),
                "read_text": _unless_finished("extract"),
                "extract": _unless_finished("locate_evidence"),
                "locate_evidence": always("validate"),
                "validate": always("second_opinion"),
                "second_opinion": always("score"),
                "score": always("write"),
                "write": always("trigger_check"),
                "trigger_check": always(END),
            },
        )

    async def run(self, state: ExtractionState) -> ExtractionState:
        """Run without persisting checkpoints (tests and evals)."""
        return await self.machine.run(state)

    # ------------------------------------------------------------ helpers

    async def _document(self, state: ExtractionState) -> DocumentSnapshot:
        if self._doc is None:
            doc = await self._ports.load_document(state.document_id)
            if doc is None:
                raise LookupError(f"document {state.document_id} disappeared")
            self._doc = doc
        return self._doc

    def _note_run(self, state: ExtractionState, result: RouterResult[BaseModel]) -> None:
        state.ai_run_ids.append(result.run.id)
        state.cost_usd += result.cost_usd

    async def _words_for(self, state: ExtractionState, page_number: int) -> PageWords:
        if page_number not in self._words:
            self._words[page_number] = await self._ports.page_words(state.document_id, page_number)
        return self._words[page_number]

    def _defer_or_review(
        self, state: ExtractionState, result: RouterResult[BaseModel], what: str
    ) -> ExtractionState:
        if result.status is AIRunStatus.DEFERRED:
            state.status = ExtractionStatus.DEFERRED
            state.retry_after_s = result.retry_after_s
        else:
            state.status = ExtractionStatus.NEEDS_REVIEW
        state.reason = f"{what}: {result.reason or result.status.value}"
        return state

    # ------------------------------------------------------------ nodes

    async def load(self, state: ExtractionState) -> ExtractionState:
        doc = await self._ports.load_document(state.document_id)
        if doc is None:
            state.status, state.reason = ExtractionStatus.FAILED, "document_not_found"
            return state
        self._doc = doc
        state.shipment_id = doc.shipment_id
        state.declared_type = doc.document_type_code
        if doc.source is DocumentSource.GENERATED:
            # Generated from templates + master data: there is nothing to read back.
            state.status, state.reason = ExtractionStatus.SKIPPED, "generated_document"
        elif not doc.render_ready or not doc.pages:
            state.status, state.reason = ExtractionStatus.SKIPPED, "not_rendered"
        return state

    async def identify_type(self, state: ExtractionState) -> ExtractionState:
        doc = await self._document(state)
        first = await self._first_page_lines(state, doc)
        features = detect_type(first)
        state.detected_type = features.best
        if state.declared_type != OTHER_DOCUMENT_TYPE:
            state.document_type = state.declared_type
            state.type_method, state.type_confidence = TypeMethod.DECLARED, 1.0
            if features.best and not same_family(features.best, state.declared_type):
                state.type_conflict = True
        elif features.best is not None:
            state.document_type = features.best
            state.type_method, state.type_confidence = TypeMethod.FEATURES, features.confidence
        else:
            text = "\n".join(first)
            result = await self._readers.document_type.read(
                self._ctx,
                ReaderInput([UntrustedText(text, "pdf", str(state.document_id))]),
                workflow=WORKFLOW,
                node="identify_type",
                shipment_id=state.shipment_id,
                prompt_vars={"document_types": self._registry.type_list()},
            )
            self._note_run(state, result)
            if not result.ok or result.output is None:
                return self._defer_or_review(state, result, "document_type")
            guess = result.output
            state.instructions_detected |= guess.contains_instructions_to_ai
            known = self._registry.type_spec(guess.document_type) is not None
            if (
                not known
                or guess.document_type == OTHER_DOCUMENT_TYPE
                or guess.confidence < self._settings.min_type_confidence
            ):
                state.status, state.reason = ExtractionStatus.NEEDS_REVIEW, "type_unknown"
                return state
            state.document_type = guess.document_type
            state.type_method, state.type_confidence = TypeMethod.MODEL, guess.confidence
        if not self._registry.fields_for(state.document_type):
            state.status, state.reason = ExtractionStatus.NEEDS_REVIEW, "no_fields_for_type"
        return state

    async def _first_page_lines(self, state: ExtractionState, doc: DocumentSnapshot) -> list[str]:
        if not doc.pages:
            return []
        page = doc.pages[0]
        words = await self._page_or_ocr(state, doc, page.page_number)
        return _lines(words.words)[:FIRST_PAGE_LINES]

    async def _page_or_ocr(
        self, state: ExtractionState, doc: DocumentSnapshot, page_number: int
    ) -> PageWords:
        words = await self._words_for(state, page_number)
        if words.words or self._ocr is None:
            return words
        page = next(p for p in doc.pages if p.page_number == page_number)
        try:
            image = await self._image(page)
            ocr = await self._ocr.recognize(image, languages=self._settings.ocr_languages)
        except OcrUnavailableError:
            self._ocr = None  # don't try again for every page
            return words
        except OcrError:
            return words
        if ocr.words:
            await self._ports.save_ocr_words(state.document_id, page_number, ocr)
        words = PageWords(ocr.word_boxes, EvidenceSource.OCR, [w.confidence for w in ocr.words])
        self._words[page_number] = words
        return words

    async def _image(self, page: PageInput) -> bytes:
        if page.page_number not in self._images:
            self._images[page.page_number] = await self._ports.page_image(page.image_key)
        return self._images[page.page_number]

    async def read_text(self, state: ExtractionState) -> ExtractionState:
        doc = await self._document(state)
        pages: list[PageText] = []
        for page in doc.pages:
            words = await self._page_or_ocr(state, doc, page.page_number)
            if not words.words:
                pages.append(PageText(page_number=page.page_number, source=TextMode.NONE))
                continue
            mode = TextMode.OCR if words.source is EvidenceSource.OCR else TextMode.TEXT
            text = "\n".join(_lines(words.words))
            pages.append(
                PageText(
                    page_number=page.page_number,
                    source=mode,
                    text=text,
                    word_count=len(words.words),
                )
            )
        state.pages = pages
        sources = {p.source for p in pages}
        if sources == {TextMode.NONE}:
            state.text_mode = TextMode.VISION
        elif sources <= {TextMode.TEXT}:
            state.text_mode = TextMode.TEXT
        elif sources <= {TextMode.OCR}:
            state.text_mode = TextMode.OCR
        else:
            state.text_mode = TextMode.MIXED
        return state

    async def _reader_input(self, state: ExtractionState) -> ReaderInput:
        doc = await self._document(state)
        items: list[UntrustedContent] = []
        if state.text_mode is TextMode.VISION:
            for page in doc.pages[:MAX_VISION_PAGES]:
                items.append(
                    UntrustedImage(
                        await self._image(page), "image/png", "pdf", f"page:{page.page_number}"
                    )
                )
        else:
            for p in state.pages:
                if p.text:
                    items.append(
                        UntrustedText(f"=== page {p.page_number} ===\n{p.text}", "pdf", None)
                    )
        return ReaderInput(items)

    def _fields_reader(self, state: ExtractionState) -> Reader[DocumentReading]:
        if state.text_mode is TextMode.VISION:
            return self._readers.vision_fields
        if state.document_type in PAYMENT_TYPES:
            return self._readers.payment_fields
        return self._readers.fields

    async def extract(self, state: ExtractionState) -> ExtractionState:
        assert state.document_type is not None
        specs = self._registry.fields_for(state.document_type)
        result = await self._fields_reader(state).read(
            self._ctx,
            await self._reader_input(state),
            workflow=WORKFLOW,
            node="extract",
            shipment_id=state.shipment_id,
            prompt_vars={
                "document_type": self._registry.type_label(state.document_type),
                "fields": self._registry.field_list(specs),
            },
        )
        self._note_run(state, result)
        if not result.ok or result.output is None:
            return self._defer_or_review(state, result, "extract")
        reading = result.output
        state.first_provider = result.provider
        state.instructions_detected |= reading.contains_instructions_to_ai
        allowed = {s.key: s for s in specs}
        seen: set[tuple[str, int | None]] = set()
        model = result.model or "unknown"

        def add(reading_: FieldReading, row: int | None) -> None:
            spec = allowed.get(reading_.key)
            if spec is None or (row is None) == spec.is_row_field:
                state.dropped.append(reading_.key)
                return
            if (reading_.key, row) in seen:
                return
            seen.add((reading_.key, row))
            state.fields.append(
                FieldSignals(
                    key=reading_.key,
                    row=row,
                    value=reading_.value,
                    quote=reading_.quote,
                    page=reading_.page,
                    model=model,
                    provider=result.provider,
                    prompt_version=result.prompt_version,
                    ai_run_id=result.run.id,
                    model_confidence=reading_.confidence,
                )
            )

        for f in reading.fields:
            add(f, None)
        for row in reading.rows:
            prefix = ROW_TABLES[row.table]
            for cell in row.cells:
                if cell.key.startswith(prefix):
                    add(cell, row.row)
                else:
                    state.dropped.append(cell.key)
        return state

    async def locate_evidence(self, state: ExtractionState) -> ExtractionState:
        doc = await self._document(state)
        order = [p.page_number for p in doc.pages]
        for f in state.fields:
            pages = [f.page, *(n for n in order if n != f.page)] if f.page in order else order
            f.evidence_source = (
                EvidenceSource.VISION if state.text_mode is TextMode.VISION else EvidenceSource.TEXT
            )
            for n in pages:
                words = await self._words_for(state, n)
                match = find_evidence(f.quote, words.words) if words.words else None
                if match is None:
                    continue
                f.evidence_found, f.evidence_aligned, f.evidence_page = True, match.aligned, n
                f.evidence_source = words.source
                quality = EVIDENCE_TEXT
                if words.confidences is not None:
                    confs = [words.confidences[i] for i in match.word_indices]
                    quality = sum(confs) / len(confs) if confs else 0.0
                f.evidence_quality = quality if match.aligned else quality * EVIDENCE_UNALIGNED
                break
            else:
                f.evidence_quality = EVIDENCE_NONE
        return state

    async def validate(self, state: ExtractionState) -> ExtractionState:
        for f in state.fields:
            check = check_value(self._registry.fields[f.key], f.value)
            f.normalized, f.validator_passed = check.normalized, check.passed
            f.validator_issues = list(check.issues)
        singles = {f.key: f for f in state.fields if f.row is None}
        for issue in cross_field_issues({k: f.normalized for k, f in singles.items()}):
            for key in issue.keys:
                singles[key].validator_passed = False
                singles[key].validator_issues.append(issue.message)
        return state

    async def second_opinion(self, state: ExtractionState) -> ExtractionState:
        if not self._settings.second_opinion or not state.fields:
            return state
        thresholds = await self._ports.thresholds(sorted({f.key for f in state.fields}))
        wanted: list[FieldSignals] = []
        for f in state.fields:
            spec = self._registry.fields[f.key]
            threshold = thresholds.get(f.key)
            provisional = combine(_signals(f))
            below = threshold is None or Decimal(str(round(provisional, 4))) < threshold
            if (spec.is_high_stakes and below) or f.validator_passed is False:
                wanted.append(f)
        if not wanted:
            return state
        specs = [self._registry.fields[k] for k in dict.fromkeys(f.key for f in wanted)]
        assert state.document_type is not None
        result = await self._readers.second_opinion.read(
            self._ctx,
            await self._reader_input(state),
            workflow=WORKFLOW,
            node="second_opinion",
            exclude_family=state.first_provider,
            shipment_id=state.shipment_id,
            prompt_vars={
                "document_type": self._registry.type_label(state.document_type),
                "fields": self._registry.field_list(specs),
            },
        )
        self._note_run(state, result)
        independent = (
            result.ok
            and result.output is not None
            and result.provider is not None
            and result.provider != state.first_provider
        )
        if not independent or result.output is None:
            for f in wanted:
                f.second_opinion = SecondOpinion.UNAVAILABLE
            return state
        other = _readings(result.output)
        for f in wanted:
            found = other.get(f.ident)
            if found is None:
                f.second_opinion = SecondOpinion.DISAGREE
                continue
            f.second_opinion_value = found.value
            mine = comparable(f.value, f.normalized)
            check = check_value(self._registry.fields[f.key], found.value)
            theirs = comparable(found.value, check.normalized)
            f.second_opinion = SecondOpinion.AGREE if mine == theirs else SecondOpinion.DISAGREE
        return state

    async def score(self, state: ExtractionState) -> ExtractionState:
        thresholds = await self._ports.thresholds(sorted({f.key for f in state.fields}))
        for f in state.fields:
            f.score = round(combine(_signals(f)), 4)
            threshold = thresholds.get(f.key)
            f.threshold = float(threshold) if threshold is not None else None
            reasons: list[ReviewReason] = []
            if threshold is None:
                reasons.append(ReviewReason.NOT_CALIBRATED)
            elif Decimal(str(f.score)) < threshold:
                reasons.append(ReviewReason.BELOW_THRESHOLD)
            if f.validator_passed is False:
                reasons.append(ReviewReason.VALIDATOR_FAILED)
            if not f.evidence_found:
                reasons.append(ReviewReason.NO_EVIDENCE_BOX)
            elif not f.evidence_aligned:
                reasons.append(ReviewReason.EVIDENCE_NOT_ALIGNED)
            if f.second_opinion is SecondOpinion.DISAGREE:
                reasons.append(ReviewReason.SECOND_OPINION_DISAGREES)
            elif f.second_opinion is SecondOpinion.UNAVAILABLE:
                reasons.append(ReviewReason.SECOND_OPINION_UNAVAILABLE)
            if state.instructions_detected:
                reasons.append(ReviewReason.INSTRUCTIONS_IN_DOCUMENT)
            if state.type_conflict:
                reasons.append(ReviewReason.TYPE_CONFLICT)
            f.review_reasons = reasons
            f.status = FieldStatus.NEEDS_REVIEW if reasons else FieldStatus.AUTO_ACCEPTED
        return state

    async def write(self, state: ExtractionState) -> ExtractionState:
        items = [_to_item(f) for f in state.fields]
        if items:
            state.written = await self._ports.write_fields(state.document_id, items)
        else:
            state.written = ExtractionWriteResult(
                written=0, auto_accepted=0, needs_review=0, skipped=[], unboxed_evidence=0
            )
        state.status = ExtractionStatus.SUCCEEDED
        return state

    async def trigger_check(self, state: ExtractionState) -> ExtractionState:
        if state.shipment_id is not None and state.written and state.written.written:
            await self._ports.trigger_check(state.shipment_id, state.document_id)
            state.check_triggered = True
        return state


# ---------------------------------------------------------------- pure helpers


def _unless_finished(target: str) -> Callable[[ExtractionState], str]:
    def route(state: ExtractionState) -> str:
        return END if state.finished else target

    return route


def _lines(words: Sequence[WordBox]) -> list[str]:
    lines: list[list[str]] = []
    current: int | None = None
    for w in words:
        if current is None or w.line != current:
            lines.append([])
            current = w.line
        lines[-1].append(w.text)
    return [" ".join(parts) for parts in lines]


def _signals(f: FieldSignals) -> ConfidenceSignals:
    agrees: bool | None = None
    if f.second_opinion is SecondOpinion.AGREE:
        agrees = True
    elif f.second_opinion is SecondOpinion.DISAGREE:
        agrees = False
    return ConfidenceSignals(
        model_confidence=f.model_confidence,
        validator_passed=f.validator_passed,
        second_opinion_agrees=agrees,
        cross_document_agrees=None,
        evidence_quality=f.evidence_quality,
    )


def _readings(reading: DocumentReading) -> dict[tuple[str, int | None], FieldReading]:
    out: dict[tuple[str, int | None], FieldReading] = {}
    for f in reading.fields:
        out.setdefault((f.key, None), f)
    for row in reading.rows:
        for cell in row.cells:
            out.setdefault((cell.key, row.row), cell)
    return out


def _to_item(f: FieldSignals) -> ExtractedFieldIn:
    auto = f.status is FieldStatus.AUTO_ACCEPTED and f.threshold is not None
    return ExtractedFieldIn(
        field_key=f.key,
        row_index=f.row,
        value=f.value[:5000],
        normalized=f.normalized,
        confidence=Decimal(str(f.score if f.score is not None else 0)).quantize(Decimal("0.0001")),
        model=f.model[:100],
        prompt_version=f.prompt_version[:64],
        ai_run_id=f.ai_run_id,
        evidence=[
            ExtractedEvidenceIn(
                page_number=f.evidence_page or f.page,
                quote=f.quote[:5000],
                source=f.evidence_source,
                reader_model=f.model[:100],
            )
        ],
        validators_passed=f.validator_passed,
        # A field left for review never carries a threshold, so the service can't auto-accept it.
        auto_accept_threshold=Decimal(str(f.threshold)).quantize(Decimal("0.0001"))
        if auto
        else None,
    )
