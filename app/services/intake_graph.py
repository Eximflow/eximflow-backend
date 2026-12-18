"""IntakeGraph — the Smart inbox workflow for one stored inbound message (BUILD_PROMPT §8.1;
ADR 0049). A small typed state machine (ADR 0002 allows plain code for short workflows):

    load ──► language ──► (translate) ──► screen ──► link ──► classify ──► attachments ──► persist
      │                        │                                  │
      └─ already analysed ─► END   deferred ─► persist (deferred) ◄┘ deferred / needs_review

- `load` skips messages already analysed (a re-delivered task is a no-op) and outbound messages.
- `language` is deterministic; `translate` (a reader) runs only when it isn't sure the text is
  English. The original is kept; the English rendering is stored next to it.
- `screen` adds deterministic flags (prompt injection, credential phishing); `classify` (a
  `decide`-tier reader) may add more from its booleans. Flags only ever get added; every one of
  them holds the thread. The ingest screen (ADR 0036) ran before this workflow.
- `link` is deterministic: candidates from references, party, products and timing, scored.
- `persist` is the only write, in one tenant transaction: thread flags/hold/summary/link, the
  analysis row (the Inbox card), commitments + their timers, attachments into Documents, a
  requirement for new RFQs, and suggested actions as proposals through `ApprovalService`.
  Nothing is sent from here: a proposal is an approval (or a policy-allowed outbox item).

Untrusted message text reaches only the readers. Recipients come from the thread's party and its
contacts in master data; amounts never come from message text.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Awaitable, Callable, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Protocol

from pydantic import JsonValue

from app.ai.confidence import ConfidenceSignals, combine
from app.ai.readers.base import ReaderInput, UntrustedText
from app.ai.readers.intake import (
    IntakeClassifyReader,
    TranslationReader,
    evidence_share,
    quote_found,
)
from app.ai.schemas.intake import IntakeClassification
from app.clients.queue.base import TaskQueue
from app.clients.storage.base import ObjectStorage
from app.core import clock, copy
from app.core.ai_features import AIFeature, AIMode
from app.core.approval_constants import ActionType, AutomationKey
from app.core.constants import AIRunStatus, AuditAction, PartyRole, TaskQueueName
from app.core.delivery import recipient_time_zone
from app.core.exceptions import AppError, NotFoundError
from app.core.intake_constants import (
    COMMITMENT_CHECK_TIMER,
    WORKFLOW,
    AnalysisStatus,
    CommitmentStatus,
    IntakeIntent,
    LinkDecision,
    LinkTargetType,
    SuggestedActionKind,
)
from app.core.integration_constants import (
    LinkStatus,
    MessageDirection,
    ReferenceKind,
    RiskFlag,
)
from app.core.logging import get_logger
from app.core.provenance import ContentProvenance, Provenance
from app.core.shadow import SHADOW_PAYMENT_ADVICE_TASK, ShadowJob, shadow_scope
from app.core.tenancy import TenantContext
from app.db.session import DbSession, SessionMaker, tenant_session
from app.models.intake import Commitment, MessageAnalysis
from app.models.message import MessageThread
from app.models.party import Contact
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.document import DocumentRepositories
from app.repositories.identity import TenantRepository
from app.repositories.intake import CatalogueItem, IntakeRepositories, RefHit
from app.repositories.message import MessageAttachmentRepository
from app.repositories.reliability import TimerRepository
from app.repositories.shadow import ShadowRunRepository
from app.repositories.unit_of_work import UnitOfWork
from app.schemas.approval import ProposalCreate, Reasoning
from app.schemas.document import DocumentUploadMeta, UploadedFile
from app.schemas.orders import RequirementCreate
from app.schemas.shadow import IntentShadowOutput, LinkShadowOutput, ShadowRunCreate
from app.services import ai_usage_emitters as emit
from app.services.ai_feature_service import AIFeatureGate
from app.services.ai_usage_service import UsageMeter
from app.services.approval_service import ApprovalSettings
from app.services.document_service import DocumentService
from app.services.intake.channels import reply_channel, requirement_source
from app.services.intake.commitments import resolve_due, zone
from app.services.intake.drafts import ack_body, local_label
from app.services.intake.language import detect_language
from app.services.intake.linking import (
    LinkCandidate,
    LinkResult,
    MatchedRef,
    ScoredCandidate,
    decide_link,
)
from app.services.intake.signals import (
    HOLDING_FLAGS,
    SignalHit,
    deterministic_signals,
    reader_signals,
)
from app.services.intake.wiring import (
    approval_service,
    follow_up_service,
    requirement_service,
)
from app.services.shadow.sink import DbShadowSink

log = get_logger("intake.graph")

SUBJECT = "message_thread"
COMMITMENT_SUBJECT = "commitment"
END = "end"
MAX_STEPS = 12
MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
MAX_BODY_CHARS = 60_000

# Attachments of these intents are filed under a known document type; others as OTHER.
ATTACHMENT_TYPES: dict[IntakeIntent, str] = {
    IntakeIntent.BL_DRAFT: "BL_DRAFT",
    IntakeIntent.BOOKING_CONFIRMATION: "BKG",
    IntakeIntent.PAYMENT_ADVICE: "PAYMENT_ADVICE",
    IntakeIntent.PURCHASE_ORDER: "PO",
}
ACK_INTENTS = frozenset(
    {IntakeIntent.PURCHASE_ORDER, IntakeIntent.COMPLAINT, IntakeIntent.PAYMENT_ADVICE}
)


class RequirementAnalyser(Protocol):
    async def analyse(self, ctx: TenantContext, requirement_id: uuid.UUID) -> object: ...


DocumentFactory = Callable[[TenantContext, DocumentRepositories], DocumentService]


@dataclass(frozen=True)
class IntakeSettings:
    approvals: ApprovalSettings = field(default_factory=ApprovalSettings)
    # Below this combined intent confidence the card is "needs review" and nothing is proposed.
    min_intent_confidence: float = 0.5


@dataclass(frozen=True)
class IntakeOutcome:
    message_id: uuid.UUID
    status: AnalysisStatus | None
    skipped: bool = False
    retry_after_s: float | None = None
    analysis_id: uuid.UUID | None = None
    requirement_id: uuid.UUID | None = None
    approval_ids: tuple[uuid.UUID, ...] = ()
    held: bool = False
    link_decision: LinkDecision | None = None
    # Shadow mode (ADR 0212): what the run would have done went to these shadow runs only.
    shadow_run_ids: tuple[uuid.UUID, ...] = ()


@dataclass(frozen=True, slots=True)
class _Msg:
    id: uuid.UUID
    created_at: datetime
    thread_id: uuid.UUID
    channel: str
    from_address: str | None
    subject: str | None
    sent_at: datetime | None
    body_text_key: str | None
    preview: str
    attachment_count: int


@dataclass(frozen=True, slots=True)
class _Att:
    id: uuid.UUID
    filename: str
    mime_type: str | None
    storage_key: str | None
    risk_reason: str | None
    data: bytes | None = None


@dataclass
class _State:
    ctx: TenantContext
    message_id: uuid.UUID
    msg: _Msg | None = None
    thread_party_id: uuid.UUID | None = None
    thread_held: bool = False
    thread_refs: list[tuple[ReferenceKind, str]] = field(default_factory=list)
    already_linked: bool = False
    party_country: str | None = None
    party_is_customer: bool = False
    tz: str = "UTC"
    attempts: int = 1
    original: str = ""
    english: str | None = None
    language: str | None = None
    translated: bool = False
    translation_key: str | None = None
    status: AnalysisStatus = AnalysisStatus.COMPLETED
    reason: str | None = None
    retry_after_s: float | None = None
    skipped: bool = False
    hits: list[SignalHit] = field(default_factory=list)
    link: LinkResult | None = None
    product_ids: list[uuid.UUID] = field(default_factory=list)
    cls: IntakeClassification | None = None
    confidence: float | None = None
    model: str | None = None
    prompt_version: str | None = None
    runs: dict[str, str] = field(default_factory=dict)
    attachments: list[_Att] = field(default_factory=list)
    outcome: IntakeOutcome | None = None
    # Smart inbox in shadow mode (ADR 0212): nothing is written but shadow runs.
    shadow: bool = False

    def sources(self) -> list[UntrustedText]:
        items = [UntrustedText(self.original, source=self._source(), ref=str(self.message_id))]
        if self.english:
            items.append(UntrustedText(self.english, source="translation"))
        return items

    def _source(self) -> str:
        return self.msg.channel if self.msg else "email"

    @property
    def held(self) -> bool:
        return self.thread_held or any(h.flag in HOLDING_FLAGS for h in self.hits)


def _word_in(text: str, needle: str) -> bool:
    if len(needle) < 3:
        return False
    return re.search(r"(?<!\w)" + re.escape(needle.casefold()) + r"(?!\w)", text) is not None


def products_named(text: str, catalogue: Sequence[CatalogueItem]) -> list[uuid.UUID]:
    """Catalogue products whose SKU or full name appears in the text (deterministic)."""
    folded = text.casefold()
    return [p.id for p in catalogue if _word_in(folded, p.sku) or _word_in(folded, p.name)]


def build_candidates(
    hits: Sequence[RefHit], product_counts: dict[uuid.UUID, int]
) -> list[LinkCandidate]:
    by_target: dict[tuple[LinkTargetType, uuid.UUID], LinkCandidate] = {}
    for h in hits:
        key = (h.target_type, h.target_id)
        refs: tuple[MatchedRef, ...] = ()
        if h.kind is not None and h.value:
            refs = (MatchedRef(h.kind, h.value),)
        current = by_target.get(key)
        if current is None:
            by_target[key] = LinkCandidate(
                target_type=h.target_type,
                target_id=h.target_id,
                label=h.label,
                party_id=h.party_id,
                active=h.active,
                matched_refs=refs,
                product_hits=product_counts.get(h.target_id, 0),
                sales_order_id=h.sales_order_id,
            )
        elif refs:
            merged = tuple(dict.fromkeys((*current.matched_refs, *refs)))
            by_target[key] = LinkCandidate(
                target_type=current.target_type,
                target_id=current.target_id,
                label=current.label,
                party_id=current.party_id,
                active=current.active,
                matched_refs=merged,
                product_hits=current.product_hits,
                sales_order_id=current.sales_order_id,
            )
    return list(by_target.values())


def _candidates_json(result: LinkResult) -> list[dict[str, Any]]:
    return [
        {
            "target_type": c.target_type.value,
            "target_id": str(c.target_id),
            "label": c.label,
            "score": c.score,
            "signals": [s.value for s in c.signals],
            "matched_refs": [{"kind": r.kind.value, "value": r.value} for r in c.matched_refs],
        }
        for c in result.ranked
    ]


class IntakeGraph:
    def __init__(
        self,
        sessions: SessionMaker,
        *,
        storage: ObjectStorage,
        translator: TranslationReader,
        classifier: IntakeClassifyReader,
        documents: DocumentFactory | None = None,
        requirements: RequirementAnalyser | None = None,
        settings: IntakeSettings | None = None,
        features: AIFeatureGate | None = None,
        queue: TaskQueue | None = None,
    ) -> None:
        self._sessions = sessions
        # Smart inbox switch (ADR 0080): off, a stored message stays in the inbox unanalysed;
        # in shadow (ADR 0212) it is analysed but only shadow runs are written.
        self._features = features
        # Starts the shadow payment suggestion for a bank advice (Collections in shadow).
        self._queue = queue
        self._storage = storage
        self._translator = translator
        self._classifier = classifier
        self._documents = documents
        self._requirements = requirements
        self._settings = settings or IntakeSettings()
        self._nodes: dict[str, Callable[[_State], Awaitable[str]]] = {
            "load": self._load,
            "language": self._language,
            "translate": self._translate,
            "screen": self._screen,
            "link": self._link,
            "classify": self._classify,
            "attachments": self._prepare_attachments,
            "persist": self._persist,
        }

    # ================================================================ runner

    async def run(self, ctx: TenantContext, message_id: uuid.UUID) -> IntakeOutcome:
        mode = AIMode.ON
        if self._features is not None:
            mode = await self._features.mode(ctx, AIFeature.SMART_INBOX)
        if mode is AIMode.OFF:
            log.info("intake_skipped_ai_off", message_id=str(message_id))
            return IntakeOutcome(message_id, None, skipped=True)
        state = _State(ctx=ctx, message_id=message_id, shadow=mode is AIMode.SHADOW)
        with shadow_scope(ShadowJob.INTAKE_INTENT) if state.shadow else nullcontext():
            await self._walk(state)
        if state.outcome is not None:
            outcome = state.outcome
        else:
            outcome = IntakeOutcome(message_id, None, skipped=True)
        await self._payment_advice_in_shadow(state)
        if outcome.requirement_id is not None and self._requirements is not None:
            try:
                await self._requirements.analyse(ctx, outcome.requirement_id)
            except Exception as exc:  # noqa: BLE001 - the card is committed; a failed analysis
                # must not fail (and re-queue) intake. It can be re-run from the Orders screen.
                log.warning("requirement_analysis_failed", error=type(exc).__name__)
        return outcome

    async def _walk(self, state: _State) -> None:
        node = "load"
        for _ in range(MAX_STEPS):
            if node == END:
                return
            node = await self._nodes[node](state)
        raise RuntimeError("intake graph did not terminate")  # pragma: no cover

    async def _payment_advice_in_shadow(self, st: _State) -> None:
        """A bank advice while Collections runs in shadow: start the shadow payment suggestion
        (the person's own `POST /payments` is what it is compared with, ADR 0212)."""
        cls = st.cls
        if cls is None or st.held or self._queue is None or self._features is None:
            return
        if st.status is not AnalysisStatus.COMPLETED or st.outcome is None or st.outcome.skipped:
            return
        if IntakeIntent.PAYMENT_ADVICE not in (cls.intent, *cls.secondary_intents):
            return
        if await self._features.mode(st.ctx, AIFeature.COLLECTIONS) is not AIMode.SHADOW:
            return
        await self._queue.enqueue(
            SHADOW_PAYMENT_ADVICE_TASK,
            st.ctx,
            {"message_id": str(st.message_id)},
            queue=TaskQueueName.AI_FAST,
        )

    # ================================================================ nodes

    async def _load(self, st: _State) -> str:
        async with tenant_session(st.ctx, self._sessions) as s:
            repos = IntakeRepositories(s)
            if st.shadow and await _shadowed_already(ShadowRunRepository(s), st.message_id):
                st.skipped = True  # analysed in shadow already (a redelivered task)
                st.outcome = IntakeOutcome(st.message_id, None, skipped=True)
                return END
            existing = await repos.analyses.by_message(st.message_id)
            if existing is not None:
                if existing.status != AnalysisStatus.DEFERRED.value:
                    st.skipped = True
                    st.outcome = IntakeOutcome(
                        st.message_id,
                        AnalysisStatus(existing.status),
                        skipped=True,
                        analysis_id=existing.id,
                    )
                    return END
                st.attempts = existing.attempts + 1
            message = await repos.lookup.message(st.message_id)
            if message is None or message.direction != MessageDirection.INBOUND.value:
                st.outcome = IntakeOutcome(st.message_id, None, skipped=True)
                return END
            thread = await repos.lookup.thread(message.thread_id)
            if thread is None:  # pragma: no cover - FK cascade
                st.outcome = IntakeOutcome(st.message_id, None, skipped=True)
                return END
            st.msg = _Msg(
                id=message.id,
                created_at=message.created_at,
                thread_id=message.thread_id,
                channel=message.channel,
                from_address=message.from_address,
                subject=message.subject,
                sent_at=message.sent_at,
                body_text_key=message.body_text_key,
                preview=message.preview,
                attachment_count=message.attachment_count,
            )
            st.thread_party_id = thread.party_id
            st.thread_held = thread.held
            st.already_linked = thread.link_status != LinkStatus.NEEDS_LINKING.value
            st.thread_refs = [
                (ReferenceKind(r["kind"]), str(r["value"]))
                for r in thread.candidate_refs
                if r.get("kind") in ReferenceKind._value2member_map_ and r.get("value")
            ]
            tenant = await TenantRepository(s).get(st.ctx.tenant_id)
            tenant_tz = tenant.timezone if tenant is not None else "UTC"
            if thread.party_id is not None:
                party = await repos.lookup.party(thread.party_id)
                st.party_country = party.country if party else None
                st.party_is_customer = bool(party and PartyRole.CUSTOMER.value in party.roles)
            st.tz = recipient_time_zone(st.party_country, tenant_tz)
            st.attachments = [
                _Att(a.id, a.filename, a.mime_type, a.storage_key, a.risk_reason)
                for a in await repos.lookup.attachments_of(message.id)
            ]
        body = ""
        if st.msg.body_text_key:
            try:
                body = (await self._storage.get(st.ctx, st.msg.body_text_key)).decode(
                    "utf-8", "replace"
                )
            except NotFoundError:
                body = st.msg.preview
        else:
            body = st.msg.preview
        subject = f"Subject: {st.msg.subject}\n\n" if st.msg.subject else ""
        st.original = (subject + body)[:MAX_BODY_CHARS]
        return "language"

    async def _language(self, st: _State) -> str:
        guess = detect_language(st.original)
        if guess.confident_english:
            st.language = guess.language or "en"
            return "screen"
        st.language = guess.language
        return "translate"

    async def _translate(self, st: _State) -> str:
        result = await self._translator.read(
            st.ctx,
            ReaderInput(items=[st.sources()[0]]),
            workflow=WORKFLOW,
            node="translate",
        )
        st.runs["translate"] = str(result.run.id)
        if result.status is AIRunStatus.DEFERRED:
            st.status = AnalysisStatus.DEFERRED
            st.reason = result.reason or "deferred"
            st.retry_after_s = result.retry_after_s
            return "persist"
        if not result.ok or result.output is None:
            st.reason = "translation_unavailable"  # classify the original instead
            return "screen"
        out = result.output
        st.language = out.language
        if not out.is_english and out.english_text.strip():
            st.english = out.english_text[:MAX_BODY_CHARS]
            st.translated = True
            if not st.shadow:  # in shadow the translation is used, never stored (ADR 0212)
                key = f"messages/translations/{st.message_id}.en.txt"
                await self._storage.put(
                    st.ctx, key, st.english.encode(), "text/plain; charset=utf-8"
                )
                st.translation_key = key
        return "screen"

    async def _screen(self, st: _State) -> str:
        seen: set[RiskFlag] = set()
        for text in (st.original, st.english or ""):
            for hit in deterministic_signals(text):
                if hit.flag not in seen:
                    seen.add(hit.flag)
                    st.hits.append(hit)
        return "link"

    async def _link(self, st: _State) -> str:
        text = f"{st.original}\n{st.english or ''}"
        async with tenant_session(st.ctx, self._sessions) as s:
            lookup = IntakeRepositories(s).lookup
            st.product_ids = products_named(text, await lookup.catalogue())
            hits = await lookup.hits_for_refs(st.thread_refs)
            order_ids = sorted(
                {h.target_id for h in hits if h.target_type is LinkTargetType.SALES_ORDER},
                key=str,
            )
            hits += await lookup.shipments_of_orders(order_ids)
            if st.thread_party_id is not None:
                hits += await lookup.open_for_party(st.thread_party_id)
            targets = sorted({(h.target_type, h.target_id) for h in hits}, key=str)
            counts = await lookup.products_on(targets, st.product_ids)
        # Party evidence only counts for customers: a forwarder or line writing about a shipment
        # is normal, and must not be penalised for not being its customer.
        st.link = decide_link(
            build_candidates(hits, counts),
            st.thread_party_id if st.party_is_customer else None,
            held=st.held,
            already_linked=st.already_linked,
        )
        return "classify"

    async def _classify(self, st: _State) -> str:
        assert st.msg is not None
        sent = (st.msg.sent_at or st.msg.created_at).astimezone(zone(st.tz))
        result = await self._classifier.read(
            st.ctx,
            ReaderInput(
                items=st.sources(),
                context={
                    "channel": st.msg.channel,
                    "sent_at_local": sent.strftime("%Y-%m-%dT%H:%M"),
                    "sender_known": "yes" if st.thread_party_id else "no",
                },
            ),
            workflow=WORKFLOW,
            node="classify",
        )
        st.runs["classify"] = str(result.run.id)
        st.model = result.model
        st.prompt_version = result.prompt_version
        if result.status is AIRunStatus.DEFERRED:
            st.status = AnalysisStatus.DEFERRED
            st.reason = result.reason or "deferred"
            st.retry_after_s = result.retry_after_s
            return "persist"
        if not result.ok or result.output is None:
            st.status = AnalysisStatus.NEEDS_REVIEW
            st.reason = result.reason or "no_valid_output"
            return "attachments"
        cls = result.output
        st.cls = cls
        share = evidence_share(cls.evidence, st.sources())
        st.confidence = round(
            combine(ConfidenceSignals(model_confidence=cls.confidence, evidence_quality=share)), 4
        )
        evidence = next((q for q in cls.evidence if quote_found(q, st.sources())), None)
        for hit in reader_signals(
            instructions_to_ai=cls.contains_instructions_to_ai,
            phishing=cls.looks_like_phishing,
            bank_change=cls.mentions_bank_details_change,
            evidence=evidence,
        ):
            if hit.flag not in {h.flag for h in st.hits}:
                st.hits.append(hit)
        if st.confidence < self._settings.min_intent_confidence:
            st.status = AnalysisStatus.NEEDS_REVIEW
            st.reason = "low_confidence"
        return "attachments"

    async def _prepare_attachments(self, st: _State) -> str:
        if self._documents is None or st.held or st.shadow:
            return "persist"
        loaded: list[_Att] = []
        for att in st.attachments:
            if att.storage_key is None or att.risk_reason is not None:
                loaded.append(att)
                continue
            try:
                data = await self._storage.get(st.ctx, att.storage_key)
            except NotFoundError:
                data = None
            if data is not None and len(data) > MAX_ATTACHMENT_BYTES:
                data = None
            loaded.append(
                _Att(att.id, att.filename, att.mime_type, att.storage_key, att.risk_reason, data)
            )
        st.attachments = loaded
        return "persist"

    # ================================================================ persist

    async def _persist(self, st: _State) -> str:
        assert st.msg is not None
        if st.shadow:
            return await self._persist_shadow(st)
        ctx = st.ctx
        new_docs: list[uuid.UUID] = []
        async with tenant_session(ctx, self._sessions) as s:
            repos = IntakeRepositories(s)
            thread = await repos.lookup.thread(st.msg.thread_id, lock=True)
            assert thread is not None
            row = await repos.analyses.by_message(st.message_id, lock=True)
            if row is not None and row.status != AnalysisStatus.DEFERRED.value:
                st.outcome = IntakeOutcome(
                    st.message_id, AnalysisStatus(row.status), skipped=True, analysis_id=row.id
                )
                return END
            if st.status is AnalysisStatus.DEFERRED:
                row = await self._write_deferred(repos, row, st, thread)
                st.outcome = IntakeOutcome(
                    st.message_id,
                    AnalysisStatus.DEFERRED,
                    retry_after_s=st.retry_after_s,
                    analysis_id=row.id,
                )
                return END

            await self._apply_flags(s, thread, st)
            held = thread.held
            status = st.status
            if held and status is AnalysisStatus.COMPLETED:
                status = AnalysisStatus.HELD
            cls = st.cls
            if cls is not None:
                thread.summary = cls.summary[:500]

            link = st.link or LinkResult(LinkDecision.NEEDS_LINKING, None)
            if held and link.decision is LinkDecision.AUTO_LINKED:  # held after linking ran
                link = LinkResult(LinkDecision.NOT_LINKED_HELD, None, link.ranked)
            linked = await self._apply_link(s, st, thread, link)

            commitment = await self._commitments(repos, s, thread, st)
            attachments = await self._route_attachments(s, thread, st, cls, held, new_docs)
            requirement_id = None
            if (
                cls is not None
                and cls.intent is IntakeIntent.RFQ
                and status is AnalysisStatus.COMPLETED
            ):
                requirement_id = await self._requirement(repos, s, thread, st)
            actions = await self._suggest(repos, s, thread, st, status, link, attachments)

            values: dict[str, Any] = {
                "status": status.value,
                "reason": st.reason,
                "attempts": st.attempts,
                "language": st.language,
                "translated": st.translated,
                "translation_key": st.translation_key,
                "intent": cls.intent.value if cls else None,
                "secondary_intents": [i.value for i in cls.secondary_intents] if cls else [],
                "confidence": Decimal(str(st.confidence)) if st.confidence is not None else None,
                "evidence": [
                    {"quote": q, "found": quote_found(q, st.sources())} for q in cls.evidence
                ]
                if cls
                else [],
                "summary": cls.summary[:300] if cls else None,
                "facts": [
                    {
                        "kind": f.kind.value,
                        "label": f.label,
                        "value": f.value,
                        "evidence": f.evidence,
                        "found": quote_found(f.evidence, st.sources()),
                    }
                    for f in cls.facts
                ]
                if cls
                else [],
                "urgency": cls.urgency.value if cls else None,
                "risk_flags": [h.flag.value for h in st.hits],
                "risk_details": [
                    {"flag": h.flag.value, "detail": h.detail, "evidence": h.evidence}
                    for h in st.hits
                ],
                "link_decision": link.decision.value,
                "link_candidates": _candidates_json(link),
                "linked_target_type": linked.target_type.value if linked else None,
                "linked_target_id": linked.target_id if linked else None,
                "suggested_actions": actions,
                "attachments": attachments,
                "commitment_id": commitment.id if commitment else None,
                "requirement_id": requirement_id,
                "ai_runs": dict(st.runs),
                "model": st.model,
                "prompt_version": st.prompt_version,
            }
            if row is None:
                row = await repos.analyses.add(
                    MessageAnalysis(
                        tenant_id=ctx.tenant_id,
                        message_id=st.message_id,
                        thread_id=thread.id,
                        **values,
                    )
                )
            else:
                for key, value in values.items():
                    setattr(row, key, value)
                await repos.analyses.flush()
            await EventRepository(s).append(
                ctx,
                type="inbox.message_analysed",
                subject_type=SUBJECT,
                subject_id=thread.id,
                payload={
                    "message_id": str(st.message_id),
                    "status": status.value,
                    "intent": cls.intent.value if cls else None,
                    "link_decision": link.decision.value,
                    "held": held,
                },
            )
            # One analysed message, in the card's transaction (a redelivered task counts once).
            await emit.message_analysed(
                UsageMeter.on(ctx, s),
                message_id=st.message_id,
                thread_id=thread.id,
                ai_run_ids=st.runs.values(),
            )
            st.outcome = IntakeOutcome(
                st.message_id,
                status,
                analysis_id=row.id,
                requirement_id=requirement_id,
                approval_ids=tuple(
                    uuid.UUID(a["approval_id"]) for a in actions if a.get("approval_id")
                ),
                held=held,
                link_decision=link.decision,
            )
        # Document reading starts from the upload itself: DocumentService queues the render, and
        # the render queues the first AI reading (feat/extraction, ADR 0046).
        log.info("intake_persisted", message_id=str(st.message_id), documents=len(new_docs))
        return END

    async def _persist_shadow(self, st: _State) -> str:
        """Shadow mode (ADR 0212): record what the card, the link and the suggestions would have
        been. No analysis row, no thread change (flags, hold, summary, link), no commitment,
        requirement, document or approval: staff see the message exactly as with Smart inbox off."""
        assert st.msg is not None
        if st.status is AnalysisStatus.DEFERRED:
            # Nothing could be asked: the worker retries later; nothing to record yet.
            st.outcome = IntakeOutcome(
                st.message_id, AnalysisStatus.DEFERRED, retry_after_s=st.retry_after_s
            )
            return END
        ids: list[uuid.UUID] = []
        runs = sorted({uuid.UUID(r) for r in st.runs.values()}, key=str)
        context: dict[str, JsonValue] = {
            "message_id": str(st.message_id),
            "thread_id": str(st.msg.thread_id),
            "party_id": str(st.thread_party_id) if st.thread_party_id else None,
            "message_at": (st.msg.sent_at or st.msg.created_at).isoformat(),
        }
        async with tenant_session(st.ctx, self._sessions) as s:
            repos = IntakeRepositories(s)
            sink = DbShadowSink(st.ctx, ShadowRunRepository(s))
            link = st.link or LinkResult(LinkDecision.NEEDS_LINKING, None)
            if link.decision is not LinkDecision.ALREADY_LINKED:
                chosen = link.chosen if link.decision is LinkDecision.AUTO_LINKED else None
                ref = await sink.record(
                    ShadowRunCreate(
                        job=ShadowJob.INTAKE_LINKING,
                        subject_type=SUBJECT,
                        subject_id=st.msg.thread_id,
                        output=LinkShadowOutput(
                            decision=link.decision.value,
                            target_type=chosen.target_type.value if chosen else None,
                            target_id=chosen.target_id if chosen else None,
                            score=chosen.score if chosen else None,
                            candidates=[c.target_id for c in link.ranked[:5]],
                        ).model_dump(mode="json"),
                        context=context,
                        dedupe_key=_shadow_key(ShadowJob.INTAKE_LINKING, st.message_id),
                    )
                )
                ids.append(ref.id)
            cls = st.cls
            if cls is not None:
                ref = await sink.record(
                    ShadowRunCreate(
                        job=ShadowJob.INTAKE_INTENT,
                        subject_type=SUBJECT,
                        subject_id=st.msg.thread_id,
                        output=(await self._intent_output(repos, st, cls)).model_dump(mode="json"),
                        context=context,
                        ai_run_ids=runs,
                        model=st.model,
                        prompt_version=st.prompt_version,
                        confidence=Decimal(str(st.confidence))
                        if st.confidence is not None
                        else None,
                        dedupe_key=_shadow_key(ShadowJob.INTAKE_INTENT, st.message_id),
                    )
                )
                ids.append(ref.id)
        st.outcome = IntakeOutcome(
            st.message_id,
            st.status,
            held=st.held,
            link_decision=link.decision,
            shadow_run_ids=tuple(ids),
        )
        log.info("intake_shadow_recorded", message_id=str(st.message_id), runs=len(ids))
        return END

    async def _intent_output(
        self, repos: IntakeRepositories, st: _State, cls: IntakeClassification
    ) -> IntentShadowOutput:
        assert st.msg is not None
        intents = (cls.intent, *cls.secondary_intents)
        completed = st.status is AnalysisStatus.COMPLETED and not st.held
        acknowledge = False
        if completed and cls.intent in ACK_INTENTS and st.thread_party_id is not None:
            channel = reply_channel(st.msg.channel)
            contact = await repos.lookup.reply_contact(
                st.thread_party_id, st.msg.from_address, channel.value
            )
            acknowledge = contact is not None
        due_at = None
        if cls.commitment is not None:
            due = resolve_due(
                [cls.commitment.due_text, cls.commitment.evidence],
                cls.commitment.due_local,
                st.msg.sent_at or st.msg.created_at,
                st.tz,
            )
            due_at = due.due_at if due else None
        return IntentShadowOutput(
            intent=cls.intent.value,
            secondary_intents=[i.value for i in cls.secondary_intents],
            status=st.status.value,
            would_hold=st.held,
            risk_flags=[h.flag.value for h in st.hits],
            acknowledge=acknowledge,
            record_payment=completed and IntakeIntent.PAYMENT_ADVICE in intents,
            create_requirement=completed and cls.intent is IntakeIntent.RFQ,
            commitment_due_at=due_at,
        )

    async def _write_deferred(
        self,
        repos: IntakeRepositories,
        row: MessageAnalysis | None,
        st: _State,
        thread: MessageThread,
    ) -> MessageAnalysis:
        if row is None:
            return await repos.analyses.add(
                MessageAnalysis(
                    tenant_id=st.ctx.tenant_id,
                    message_id=st.message_id,
                    thread_id=thread.id,
                    status=AnalysisStatus.DEFERRED.value,
                    reason=st.reason,
                    attempts=st.attempts,
                    ai_runs=dict(st.runs),
                )
            )
        row.attempts = st.attempts
        row.reason = st.reason
        row.ai_runs = {**row.ai_runs, **st.runs}
        await repos.analyses.flush()
        return row

    async def _apply_flags(self, s: DbSession, thread: MessageThread, st: _State) -> None:
        if not st.hits:
            return
        new = [h for h in st.hits if h.flag.value not in thread.risk_flags]
        thread.risk_flags = [*thread.risk_flags, *(h.flag.value for h in new)]
        thread.risk_details = [
            *thread.risk_details,
            *(
                {
                    "flag": h.flag.value,
                    "detail": h.detail[:300],
                    "evidence": (h.evidence or "")[:200] or None,
                    "message_id": str(st.message_id),
                }
                for h in st.hits
            ),
        ][-50:]
        holding = [h for h in st.hits if h.flag in HOLDING_FLAGS]
        if holding and not thread.held:
            thread.held = True
            thread.hold_reason = holding[0].flag.value
            await EventRepository(s).append(
                st.ctx,
                type="inbox.thread_held",
                subject_type=SUBJECT,
                subject_id=thread.id,
                payload={"reason": thread.hold_reason, "by": "intake"},
            )
            await AuditRepository(s).record(
                st.ctx,
                action=AuditAction.UPDATE,
                subject_type=SUBJECT,
                subject_id=thread.id,
                summary="Conversation held for review",
                changes={"held": {"from": False, "to": True}, "reason": thread.hold_reason},
            )

    async def _apply_link(
        self, s: DbSession, st: _State, thread: MessageThread, link: LinkResult
    ) -> ScoredCandidate | None:
        chosen = link.chosen
        if link.decision is not LinkDecision.AUTO_LINKED or chosen is None:
            return None
        if thread.link_status != LinkStatus.NEEDS_LINKING.value:
            return None
        thread.link_status = LinkStatus.LINKED.value
        if chosen.target_type is LinkTargetType.SHIPMENT:
            thread.shipment_id = chosen.target_id
        else:
            thread.order_id = chosen.target_id
        thread.linked_by = None
        thread.linked_at = clock.now()
        await EventRepository(s).append(
            st.ctx,
            type="inbox.thread_linked",
            subject_type=SUBJECT,
            subject_id=thread.id,
            payload={
                "link_status": thread.link_status,
                "shipment_id": str(thread.shipment_id) if thread.shipment_id else None,
                "order_id": str(thread.order_id) if thread.order_id else None,
                "score": chosen.score,
                "by": "ai",
            },
        )
        await AuditRepository(s).record(
            st.ctx,
            action=AuditAction.UPDATE,
            subject_type=SUBJECT,
            subject_id=thread.id,
            summary=f"Conversation linked to {chosen.label} by AI",
            changes={
                "link_status": {"from": LinkStatus.NEEDS_LINKING.value, "to": "linked"},
                "target": {"from": None, "to": str(chosen.target_id)},
            },
        )
        return chosen

    async def _commitments(
        self, repos: IntakeRepositories, s: DbSession, thread: MessageThread, st: _State
    ) -> Commitment | None:
        assert st.msg is not None
        # An inbound message (with a file when one was promised) fulfils earlier promises.
        for open_c in await repos.commitments.open_for_thread(thread.id):
            if open_c.message_id == st.message_id:
                continue
            if open_c.involves_document and st.msg.attachment_count == 0:
                continue
            original = await repos.lookup.message(open_c.message_id)
            received = await repos.lookup.later_inbound(
                thread.id,
                original.created_at if original else open_c.created_at,
                with_attachments=open_c.involves_document,
                sent_after=original.sent_at if original else None,
                candidate_id=st.message_id,
            )
            if received is None:
                continue
            chased = open_c.status != CommitmentStatus.OPEN.value
            open_c.status = CommitmentStatus.FULFILLED.value
            open_c.resolved_at = clock.now()
            open_c.resolved_by_message_id = st.message_id
            await repos.lookup.flush()
            await TimerRepository(s).cancel_for_subject(COMMITMENT_SUBJECT, open_c.id)
            if chased:  # Follow-ups was chasing it: stop now (ADR 0063).
                await follow_up_service(st.ctx, s).resolve_commitment(open_c.id)
        cls = st.cls
        if cls is None or cls.commitment is None:
            return None
        existing = await repos.commitments.by_message(st.message_id)
        if existing is not None:
            return existing
        promise = cls.commitment
        sent = st.msg.sent_at or st.msg.created_at
        due = resolve_due([promise.due_text, promise.evidence], promise.due_local, sent, st.tz)
        if due is None:
            return None
        found = quote_found(promise.evidence, st.sources())
        confidence = combine(
            ConfidenceSignals(
                model_confidence=st.confidence, evidence_quality=1.0 if found else 0.0
            )
        )
        commitment = await repos.commitments.add(
            Commitment(
                tenant_id=st.ctx.tenant_id,
                thread_id=thread.id,
                message_id=st.message_id,
                party_id=thread.party_id,
                promise=promise.promise[:200],
                due_text=promise.due_text[:100] or None,
                due_at=due.due_at,
                check_at=due.check_at,
                due_source=due.source,
                involves_document=promise.involves_document,
                status=CommitmentStatus.OPEN.value,
                evidence=promise.evidence[:300] or None,
                confidence=Decimal(str(round(confidence, 4))),
                model=st.model,
                prompt_version=st.prompt_version,
            )
        )
        await TimerRepository(s).schedule(
            tenant_id=st.ctx.tenant_id,
            kind=COMMITMENT_CHECK_TIMER,
            subject_type=COMMITMENT_SUBJECT,
            subject_id=commitment.id,
            due_at=due.check_at,
            payload={"thread_id": str(thread.id)},
            dedupe_key=f"{COMMITMENT_CHECK_TIMER}:{commitment.id}",
        )
        await EventRepository(s).append(
            st.ctx,
            type="inbox.commitment_recorded",
            subject_type=SUBJECT,
            subject_id=thread.id,
            payload={
                "commitment_id": str(commitment.id),
                "due_at": due.due_at.isoformat(),
                "check_at": due.check_at.isoformat(),
            },
        )
        return commitment

    async def _route_attachments(
        self,
        s: DbSession,
        thread: MessageThread,
        st: _State,
        cls: IntakeClassification | None,
        held: bool,
        new_docs: list[uuid.UUID],
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for att in st.attachments:
            entry: dict[str, Any] = {
                "attachment_id": str(att.id),
                "filename": att.filename,
                "document_id": None,
                "status": "pending",
            }
            if held:
                entry["status"] = "held"
            elif att.risk_reason is not None:
                entry["status"] = "blocked"
            elif att.data is None or self._documents is None:
                entry["status"] = "not_stored"
            else:
                type_code = ATTACHMENT_TYPES.get(cls.intent) if cls else None
                meta = DocumentUploadMeta(
                    document_type_code=type_code,
                    shipment_id=thread.shipment_id,
                    sales_order_id=thread.order_id if thread.shipment_id is None else None,
                    received_via_message_id=st.message_id,
                )
                service = self._documents(st.ctx, DocumentRepositories.for_session(s))
                try:
                    async with UnitOfWork(s).savepoint():
                        result = await service.upload(
                            meta, UploadedFile(att.filename, att.mime_type, att.data)
                        )
                except AppError as exc:
                    entry["status"] = "skipped"
                    entry["reason"] = type(exc).__name__
                else:
                    doc_id = result.document.id
                    entry["document_id"] = str(doc_id)
                    entry["status"] = "routed" if result.created else "duplicate"
                    if result.created:
                        new_docs.append(doc_id)
                    stored_repo = MessageAttachmentRepository(s)
                    stored = await stored_repo.get(att.id)
                    if stored is not None and stored.document_id is None:
                        stored.document_id = doc_id
                        await stored_repo.flush()
            out.append(entry)
        return out

    async def _requirement(
        self, repos: IntakeRepositories, s: DbSession, thread: MessageThread, st: _State
    ) -> uuid.UUID | None:
        assert st.msg is not None
        existing = await repos.lookup.requirement_for_message(st.message_id)
        if existing is not None:
            return existing.id
        customer_id: uuid.UUID | None = None
        if thread.party_id is not None:
            party = await repos.lookup.party(thread.party_id)
            if party is not None and PartyRole.CUSTOMER.value in party.roles:
                customer_id = party.id
        sent = st.msg.sent_at or st.msg.created_at
        service = await requirement_service(st.ctx, s)
        detail = await service.create(
            RequirementCreate(
                customer_id=customer_id,
                source_channel=requirement_source(st.msg.channel),
                source_message_id=st.message_id,
                received_at=sent,
                notes=copy.INTAKE["requirement_notes"].format(date=sent.date().isoformat()),
            )
        )
        return detail.id

    async def _suggest(
        self,
        repos: IntakeRepositories,
        s: DbSession,
        thread: MessageThread,
        st: _State,
        status: AnalysisStatus,
        link: LinkResult,
        attachments: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        assert st.msg is not None
        actions: list[dict[str, Any]] = []
        if link.decision is LinkDecision.NEEDS_LINKING and thread.link_status == "needs_linking":
            actions.append(_action(SuggestedActionKind.LINK))
        if any(a["status"] in ("routed", "duplicate") for a in attachments):
            actions.append(_action(SuggestedActionKind.REVIEW_ATTACHMENTS))
        cls = st.cls
        if status is not AnalysisStatus.COMPLETED or cls is None or thread.held:
            return actions
        if IntakeIntent.PAYMENT_ADVICE in (cls.intent, *cls.secondary_intents):
            # Suggestion only: no approval, nothing recorded (ADR 0063).
            actions.append(_action(SuggestedActionKind.RECORD_PAYMENT))
        if cls.intent not in ACK_INTENTS or thread.party_id is None:
            return actions
        contact = await _recipient(repos, thread, st.msg)
        if contact is None:
            return actions
        party = await repos.lookup.party(thread.party_id)
        party_name = (party.display_name or party.legal_name) if party else ""
        ref = next(
            (v for k, v in st.thread_refs if k is ReferenceKind.PURCHASE_ORDER),
            None,
        )
        body = ack_body(cls.intent, contact.name, ref)
        if body is None:  # pragma: no cover - ACK_INTENTS all have templates
            return actions
        intent_label = copy.INTENT_LABELS[cls.intent.value].lower()
        proposal = ProposalCreate(
            automation=AutomationKey.SMART_INBOX,
            action_type=ActionType.SEND_MESSAGE,
            summary=copy.INTAKE["ack_summary"].format(intent=intent_label, party=party_name)[:300],
            subject_type=SUBJECT,
            subject_id=thread.id,
            channel=reply_channel(st.msg.channel),
            recipient_party_id=thread.party_id,
            recipient_contact_ids=[contact.id],
            payload={"subject": _reply_subject(st.msg.subject), "body": body},
            reasoning=Reasoning(
                trigger=copy.INTAKE["ack_trigger"].format(party=party_name, summary=cls.summary)[
                    :2000
                ],
                reasoning=copy.INTAKE["ack_reasoning"],
                if_approved=copy.INTAKE["ack_if_approved"].format(contact=contact.name),
            ),
            confidence=Decimal(str(st.confidence)) if st.confidence is not None else None,
            ai_run_id=uuid.UUID(st.runs["classify"]) if "classify" in st.runs else None,
            dedupe_key=f"intake:{st.message_id}:ack",
            inbound_excerpts=[st.original[:4000]],
            # A reader's classification of an outside message triggered it; the words are our
            # acknowledgement template (ADR 0213).
            trigger_provenance=Provenance.AI_UNTRUSTED_INPUT,
            content_provenance=ContentProvenance.TEMPLATE,
        )
        try:
            async with UnitOfWork(s).savepoint():
                outcome = await approval_service(st.ctx, s, self._settings.approvals).propose(
                    proposal
                )
        except AppError as exc:
            log.warning("intake_proposal_refused", error=type(exc).__name__)
            return actions
        actions.append(_action(SuggestedActionKind.ACKNOWLEDGE, outcome.approval.id))
        return actions


def _shadow_key(job: ShadowJob, message_id: uuid.UUID) -> str:
    return f"{job.value}:{message_id}"


async def _shadowed_already(runs: ShadowRunRepository, message_id: uuid.UUID) -> bool:
    """A redelivered task in shadow: either run of this message already exists."""
    for job in (ShadowJob.INTAKE_INTENT, ShadowJob.INTAKE_LINKING):
        if await runs.by_dedupe_key(_shadow_key(job, message_id)) is not None:
            return True
    return False


def _action(kind: SuggestedActionKind, approval_id: uuid.UUID | None = None) -> dict[str, Any]:
    return {
        "kind": kind.value,
        "label": copy.INTAKE[f"action_{kind.value}"],
        "approval_id": str(approval_id) if approval_id else None,
    }


def _reply_subject(subject: str | None) -> str | None:
    if not subject:
        return None
    clean = subject.strip()[:290]
    return clean if clean.lower().startswith("re:") else f"Re: {clean}"


async def _recipient(repos: IntakeRepositories, thread: MessageThread, msg: _Msg) -> Contact | None:
    if thread.party_id is None:
        return None
    channel = reply_channel(msg.channel)
    return await repos.lookup.reply_contact(thread.party_id, msg.from_address, channel.value)


def local_due_label(at: datetime, tz: str) -> str:
    return local_label(at.astimezone(zone(tz)))
