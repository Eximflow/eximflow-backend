"""Freight quotes ("Freight quotes", BUILD_PROMPT §8.8, ADR 0057).

- Request: draft a rate request to each chosen forwarder/carrier (recipients from master data,
  each draft goes through `ApprovalService.propose`); a `requested` quote row waits for the reply.
- Parse a reply: the message text goes through a quarantined reader into a typed quote; every
  charge must quote text that really is in the message (else the quote needs review), and an
  AI-read quote is never recommended until a person confirms it.
- Landed cost and comparison are pure (`freight.landed_cost`), exact Decimal.
- Booking request: a drafted message to the chosen provider, through Approvals.
"""

from __future__ import annotations

import builtins
import uuid
from collections.abc import Sequence
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Protocol

from app.ai.readers.base import UntrustedText
from app.ai.readers.freight_quote import FreightQuoteReader, quote_found, quote_input
from app.ai.schemas.freight_quote import FreightQuoteExtraction
from app.core import clock, copy
from app.core.approval_constants import ActionType, AutomationKey
from app.core.constants import AuditAction, Channel, PartyRole
from app.core.exceptions import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    UnprocessableError,
)
from app.core.http import ensure_version
from app.core.tenancy import TenantContext
from app.core.tracking_constants import (
    ChargeBasis,
    ChargeCode,
    ChargeSide,
    FreightQuoteSource,
    FreightQuoteStatus,
    QuoteExclusion,
)
from app.models.freight import FreightQuote, FreightQuoteLine
from app.models.party import Contact, Party
from app.repositories.freight import FREIGHT_ROLES, QuoteFilters
from app.repositories.tracking_unit import TrackingUnit
from app.schemas.approval import MoneyIn, ProposalCreate, Reasoning
from app.schemas.freight import (
    BookingRequestResult,
    ComparedQuote,
    FreightChargeIn,
    FreightCompareRequest,
    FreightComparison,
    FreightLineRead,
    FreightQuoteCreate,
    FreightQuotePage,
    FreightQuoteRead,
    FreightQuoteRequest,
    FreightRequestResult,
    QuoteSelectionResult,
    SideTotals,
    SkippedProvider,
)
from app.schemas.tracking import MoneyOut, money_out
from app.services.approval_service import ApprovalService
from app.services.freight.landed_cost import (
    ChargeInput,
    LandedCost,
    Money,
    QuoteFacts,
    compare_quotes,
    landed_cost,
)
from app.validators.container import validate_container_type
from app.validators.iso import validate_currency

SUBJECT = "freight_quote"
WORKFLOW = "freight"
LIVE_QUOTE_STATUSES = (
    FreightQuoteStatus.RECEIVED.value,
    FreightQuoteStatus.SELECTED.value,
    FreightQuoteStatus.BOOKING_REQUESTED.value,
)


class MessageTextSource(Protocol):
    """The plain text of an inbound message we stored (the inbox module provides it)."""

    async def message_text(self, message_id: uuid.UUID) -> str: ...


def quote_filters(
    *,
    shipment_id: uuid.UUID | None = None,
    origin: str | None = None,
    destination: str | None = None,
    equipment: str | None = None,
    status: FreightQuoteStatus | None = None,
    provider_party_id: uuid.UUID | None = None,
) -> QuoteFilters:
    return QuoteFilters(
        shipment_id=shipment_id,
        origin=origin.strip().upper() if origin else None,
        destination=destination.strip().upper() if destination else None,
        equipment=equipment.strip().upper() if equipment else None,
        status=status.value if status else None,
        provider_party_id=provider_party_id,
    )


def quote_facts(q: FreightQuote, lines: Sequence[FreightQuoteLine]) -> QuoteFacts:
    return QuoteFacts(
        id=q.id,
        container_count=q.container_count,
        charges=tuple(charge_input(line) for line in lines),
        transit_days=q.transit_days,
        free_days_destination=q.free_days_destination,
        per_diem_amount=q.per_diem_amount,
        per_diem_currency=q.per_diem_currency,
        valid_until=q.valid_until,
        needs_review=q.needs_review,
    )


def charge_input(line: FreightQuoteLine) -> ChargeInput:
    return ChargeInput(
        code=ChargeCode(line.charge_code),
        side=ChargeSide(line.side),
        basis=ChargeBasis(line.basis),
        unit_amount=line.unit_amount,
        currency=line.currency,
    )


def _totals(values: dict[str, Decimal]) -> list[MoneyOut]:
    return [MoneyOut(amount=v, currency=k) for k, v in sorted(values.items())]


class FreightQuoteService:
    def __init__(
        self,
        ctx: TenantContext,
        unit: TrackingUnit,
        *,
        approvals: ApprovalService | None = None,
        reader: FreightQuoteReader | None = None,
        messages: MessageTextSource | None = None,
    ) -> None:
        self._ctx = ctx
        self._u = unit
        self._approvals = approvals
        self._reader = reader
        self._messages = messages

    # ================================================================ read

    async def list(
        self, filters: QuoteFilters, *, cursor: str | None, limit: int | None
    ) -> FreightQuotePage:
        rows, next_cursor = await self._u.freight.quotes.search(filters, cursor=cursor, limit=limit)
        return FreightQuotePage(items=await self._reads(rows), next_cursor=next_cursor)

    async def get(self, quote_id: uuid.UUID) -> FreightQuoteRead:
        return (await self._reads([await self._quote(quote_id)]))[0]

    # ================================================================ create / replace

    async def create(self, data: FreightQuoteCreate) -> FreightQuoteRead:
        await self._check_refs(data.provider_party_id, data.shipment_id)
        quote = FreightQuote(
            tenant_id=self._ctx.tenant_id,
            status=FreightQuoteStatus.RECEIVED.value,
            source=FreightQuoteSource.MANUAL.value,
            received_at=clock.now(),
            pricing_issues=[],
            evidence=[],
            created_by=self._ctx.actor_id,
            updated_by=self._ctx.actor_id,
        )
        self._fill(quote, data)
        await self._u.freight.quotes.add(quote)
        await self._set_lines(quote, [self._charge(c) for c in data.charges], evidence=None)
        await self._record(quote, AuditAction.CREATE, "freight_quote.created")
        return await self.get(quote.id)

    async def replace(
        self, quote_id: uuid.UUID, data: FreightQuoteCreate, *, expected_version: int
    ) -> FreightQuoteRead:
        """A person corrects or confirms a quote: it no longer needs review."""
        quote = await self._quote(quote_id, lock=True)
        ensure_version(expected_version, quote.version)
        if quote.status == FreightQuoteStatus.BOOKING_REQUESTED.value:
            raise ConflictError(copy.FREIGHT["already_booked"], details={"code": "already_booked"})
        await self._check_refs(data.provider_party_id, data.shipment_id)
        self._fill(quote, data)
        if quote.status == FreightQuoteStatus.REQUESTED.value:
            quote.status = FreightQuoteStatus.RECEIVED.value
            quote.received_at = clock.now()
        quote.needs_review = False
        quote.version += 1
        quote.updated_by = self._ctx.actor_id
        await self._set_lines(quote, [self._charge(c) for c in data.charges], evidence=None)
        await self._record(quote, AuditAction.UPDATE, "freight_quote.updated")
        return await self.get(quote.id)

    async def confirm(self, quote_id: uuid.UUID, *, expected_version: int) -> FreightQuoteRead:
        quote = await self._quote(quote_id, lock=True)
        ensure_version(expected_version, quote.version)
        if quote.status == FreightQuoteStatus.REQUESTED.value:
            raise ConflictError(copy.FREIGHT["not_received"], details={"code": "not_received"})
        if quote.needs_review:
            quote.needs_review = False
            quote.version += 1
            quote.updated_by = self._ctx.actor_id
            await self._u.freight.quotes.flush()
            await self._record(quote, AuditAction.APPROVE, "freight_quote.confirmed")
        return await self.get(quote.id)

    def _fill(self, quote: FreightQuote, data: FreightQuoteCreate) -> None:
        quote.shipment_id = data.shipment_id
        quote.provider_party_id = data.provider_party_id
        quote.origin = data.origin
        quote.destination = data.destination
        quote.equipment = data.equipment
        quote.container_count = data.container_count
        quote.carrier_name = data.carrier_name
        quote.valid_until = data.valid_until
        quote.transit_days = data.transit_days
        quote.free_days_origin = data.free_days_origin
        quote.free_days_destination = data.free_days_destination
        quote.per_diem_amount = data.per_diem.amount if data.per_diem else None
        quote.per_diem_currency = data.per_diem.currency if data.per_diem else None
        quote.notes = data.notes

    @staticmethod
    def _charge(c: FreightChargeIn) -> ChargeInput:
        return ChargeInput(c.code, c.side, c.basis, c.unit_amount, c.currency)

    async def _set_lines(
        self,
        quote: FreightQuote,
        charges: Sequence[ChargeInput],
        *,
        evidence: Sequence[str | None] | None,
        descriptions: Sequence[str | None] | None = None,
    ) -> LandedCost:
        cost = landed_cost(charges, quote.container_count) if charges else None
        lines: list[FreightQuoteLine] = []
        for i, priced in enumerate(cost.lines if cost else ()):
            lines.append(
                FreightQuoteLine(
                    tenant_id=self._ctx.tenant_id,
                    quote_id=quote.id,
                    line_no=i + 1,
                    charge_code=priced.charge.code.value,
                    side=priced.charge.side.value,
                    basis=priced.charge.basis.value,
                    description=(descriptions[i] if descriptions else None),
                    unit_amount=priced.charge.unit_amount,
                    quantity=priced.quantity,
                    currency=priced.charge.currency,
                    amount=priced.amount,
                    evidence=_clip(evidence[i] if evidence else None, 500),
                )
            )
        await self._u.freight.lines.replace(quote.id, lines)
        if cost is None:
            quote.landed_amount, quote.landed_currency = None, None
            quote.pricing_issues = [QuoteExclusion.NO_TOTAL.value]
            cost = landed_cost([], 1)
        else:
            quote.landed_amount, quote.landed_currency = cost.total, cost.currency
            quote.pricing_issues = [i.value for i in cost.issues]
        await self._u.freight.quotes.flush()
        return cost

    # ================================================================ request quotes

    async def request_quotes(self, data: FreightQuoteRequest) -> FreightRequestResult:
        if data.shipment_id is not None:
            await self._check_shipment(data.shipment_id)
        if data.provider_party_ids:
            parties: list[Party | None] = [
                await self._u.freight.parties.get_live(pid) for pid in data.provider_party_ids
            ]
            missing = [
                pid for pid, p in zip(data.provider_party_ids, parties, strict=True) if p is None
            ]
            if missing:
                raise BadRequestError(
                    copy.FREIGHT["provider_not_found"],
                    details={"party_ids": [str(m) for m in missing]},
                )
            providers = [p for p in parties if p is not None]
        else:
            providers = (await self._u.freight.freight_parties.freight_parties())[:10]
        quotes: list[FreightQuote] = []
        skipped: list[SkippedProvider] = []
        for party in providers:
            if not set(party.roles) & set(FREIGHT_ROLES):
                skipped.append(
                    SkippedProvider(party_id=party.id, name=party.legal_name, reason="wrong_role")
                )
                continue
            contacts = await self._u.freight.freight_parties.email_contacts(party.id)
            if not contacts:
                skipped.append(
                    SkippedProvider(party_id=party.id, name=party.legal_name, reason="no_contact")
                )
                continue
            quote = await self._u.freight.quotes.add(
                FreightQuote(
                    tenant_id=self._ctx.tenant_id,
                    shipment_id=data.shipment_id,
                    provider_party_id=party.id,
                    origin=data.lane.origin,
                    destination=data.lane.destination,
                    equipment=data.equipment,
                    container_count=data.container_count,
                    status=FreightQuoteStatus.REQUESTED.value,
                    source=FreightQuoteSource.EMAIL.value,
                    pricing_issues=[QuoteExclusion.NO_TOTAL.value],
                    evidence=[],
                    created_by=self._ctx.actor_id,
                    updated_by=self._ctx.actor_id,
                )
            )
            quote.request_approval_id = await self._propose_message(
                quote,
                party,
                contacts[0],
                subject=copy.FREIGHT["request_subject"],
                body=copy.FREIGHT["request_body"],
                reasoning=copy.FREIGHT["request_reasoning"],
                if_approved=copy.FREIGHT["if_request_approved"],
                when=copy.FREIGHT["request_when"].format(date=data.cargo_ready_date.isoformat())
                if data.cargo_ready_date
                else "",
                dedupe=f"freight-rfq:{quote.id}",
            )
            await self._u.freight.quotes.flush()
            await self._record(quote, AuditAction.CREATE, "freight_quote.requested")
            quotes.append(quote)
        if not quotes and not skipped:
            raise BadRequestError(copy.FREIGHT["no_providers"])
        return FreightRequestResult(quotes=await self._reads(quotes), skipped=skipped)

    async def _propose_message(
        self,
        quote: FreightQuote,
        party: Party,
        contact: Contact,
        *,
        subject: str,
        body: str,
        reasoning: str,
        if_approved: str,
        dedupe: str,
        when: str = "",
        quoted: str = "",
    ) -> uuid.UUID:
        if self._approvals is None:  # pragma: no cover - wired in deps
            raise RuntimeError("FreightQuoteService needs an ApprovalService to draft messages")
        values = {
            "name": contact.name,
            "origin": quote.origin,
            "destination": quote.destination,
            "count": str(quote.container_count),
            "equipment": quote.equipment,
            "when": when,
            "quoted": quoted,
            "valid": quote.valid_until.isoformat() if quote.valid_until else "-",
        }
        subject_text = subject.format(**values)[:300]
        outcome = await self._approvals.propose(
            ProposalCreate(
                automation=AutomationKey.FREIGHT_QUOTES,
                action_type=ActionType.SEND_MESSAGE,
                summary=subject_text,
                subject_type=SUBJECT,
                subject_id=quote.id,
                channel=Channel.EMAIL,
                recipient_party_id=party.id,
                recipient_contact_ids=[contact.id],
                payload={"subject": subject_text, "body": body.format(**values)},
                reasoning={
                    "trigger": subject_text,
                    "reasoning": reasoning,
                    "if_approved": if_approved.format(name=contact.name),
                },
                dedupe_key=dedupe,
            )
        )
        return outcome.approval.id

    # ================================================================ parse a reply

    async def parse_reply(self, quote_id: uuid.UUID, message_id: uuid.UUID) -> FreightQuoteRead:
        quote = await self._quote(quote_id, lock=True)
        if quote.status not in (
            FreightQuoteStatus.REQUESTED.value,
            FreightQuoteStatus.RECEIVED.value,
        ):
            raise ConflictError(copy.FREIGHT["already_booked"], details={"code": "already_booked"})
        if self._reader is None or self._messages is None:  # pragma: no cover - wired in deps
            raise RuntimeError("parsing replies needs a reader and a message source")
        text = await self._messages.message_text(message_id)
        source = UntrustedText(text=text, source="email", ref=str(message_id))
        result = await self._reader.read(
            self._ctx,
            quote_input(
                [source],
                origin=quote.origin,
                destination=quote.destination,
                equipment=quote.equipment,
            ),
            workflow=WORKFLOW,
            node="parse_reply",
            shipment_id=quote.shipment_id,
        )
        if not result.ok or result.output is None:
            raise UnprocessableError(
                copy.FREIGHT["parse_failed"],
                details={"code": "parse_failed", "status": result.status.value},
            )
        out = result.output
        if not out.is_quote or not out.charges:
            raise UnprocessableError(
                copy.FREIGHT["parse_not_a_quote"], details={"code": "not_a_quote"}
            )
        charges, evidence, descriptions, found = self._extracted(out, text)
        quote.source = FreightQuoteSource.AI.value
        quote.status = FreightQuoteStatus.RECEIVED.value
        quote.received_at = clock.now()
        quote.source_message_id = message_id
        quote.carrier_name = (out.carrier_name or "")[:120] or quote.carrier_name
        quote.transit_days = out.transit_days
        quote.free_days_origin = out.free_days_origin
        quote.free_days_destination = out.free_days_destination
        quote.valid_until = _date(out.valid_until)
        if out.container_count is not None:
            quote.container_count = out.container_count
        per_diem = _money(out.per_diem_amount, out.per_diem_currency)
        quote.per_diem_amount = per_diem.amount if per_diem else None
        quote.per_diem_currency = per_diem.currency if per_diem else None
        quote.ai_run_id = result.run.id
        quote.model = result.model
        quote.prompt_version = result.prompt_version
        ratio = Decimal(found) / Decimal(len(out.charges))
        quote.confidence = min(Decimal(str(round(out.confidence, 4))), ratio).quantize(
            Decimal("0.0001")
        )
        quote.evidence = [
            {"quote": q, "found": quote_found(q, text), "message_id": str(message_id)}
            for q in out.evidence
        ]
        # Every AI-read quote waits for a person (ADR 0031 §4 until calibration exists).
        quote.needs_review = True
        issues: list[str] = []
        if found < len(out.charges):
            issues.append("evidence_missing")
        if out.equipment:
            parsed = validate_container_type(out.equipment)
            if not parsed.ok or parsed.value is None or parsed.value.code != quote.equipment:
                issues.append("equipment_mismatch")
        if out.contains_instructions_to_ai:
            issues.append("instructions_in_message")
        quote.version += 1
        quote.updated_by = self._ctx.actor_id
        cost = await self._set_lines(quote, charges, evidence=evidence, descriptions=descriptions)
        quote.pricing_issues = [*(i.value for i in cost.issues), *issues]
        await self._u.freight.quotes.flush()
        await self._record(quote, AuditAction.UPDATE, "freight_quote.read_by_ai")
        return await self.get(quote.id)

    @staticmethod
    def _extracted(
        out: FreightQuoteExtraction, text: str
    ) -> tuple[
        builtins.list[ChargeInput], builtins.list[str | None], builtins.list[str | None], int
    ]:
        charges: builtins.list[ChargeInput] = []
        evidence: builtins.list[str | None] = []
        descriptions: builtins.list[str | None] = []
        found = 0
        for c in out.charges:
            money = _money(c.amount, c.currency)
            if money is None:
                continue
            ok = quote_found(c.evidence, text)
            found += int(ok)
            charges.append(ChargeInput(c.code, c.side, c.basis, money.amount, money.currency))
            evidence.append(c.evidence if ok else None)
            descriptions.append((c.description or "")[:200] or None)
        return charges, evidence, descriptions, found

    # ================================================================ compare

    async def compare(self, data: FreightCompareRequest) -> FreightComparison:
        quotes = await self._u.freight.quotes.for_lane(
            origin=data.lane.origin,
            destination=data.lane.destination,
            equipment=data.equipment,
            statuses=LIVE_QUOTE_STATUSES,
            shipment_id=data.shipment_id,
        )
        lines = await self._u.freight.lines.for_quotes([q.id for q in quotes])
        comparison = compare_quotes(
            [quote_facts(q, lines.get(q.id, [])) for q in quotes],
            today=clock.now().date(),
            assumed_per_diem=Money(data.assumed_per_diem.amount, data.assumed_per_diem.currency)
            if data.assumed_per_diem
            else None,
        )
        reads = {r.id: r for r in await self._reads(quotes)}
        compared: list[ComparedQuote] = []
        for q in quotes:
            score = comparison.score(q.id)
            currency = score.landed.currency
            reasons = [
                self._reason(tag.value, q, score.landed, score.adjusted) for tag in score.tags
            ]
            compared.append(
                ComparedQuote(
                    quote=reads[q.id],
                    landed=money_out(score.landed.total, currency),
                    free_days_value=money_out(score.free_days_value, currency),
                    adjusted=money_out(score.adjusted, currency),
                    tags=list(score.tags),
                    reasons=reasons,
                    excluded=score.excluded,
                    excluded_reason=self._exclusion_text(
                        score.excluded, q, currency, comparison.currency
                    ),
                )
            )
        recommended = next((c for c in compared if c.quote.id == comparison.recommended), None)
        return FreightComparison(
            origin=data.lane.origin,
            destination=data.lane.destination,
            equipment=data.equipment,
            currency=comparison.currency,
            baseline_free_days=comparison.baseline_free_days,
            recommended_quote_id=comparison.recommended,
            recommendation=recommended.reasons if recommended else [],
            quotes=compared,
        )

    @staticmethod
    def _reason(tag: str, q: FreightQuote, cost: LandedCost, adjusted: Decimal | None) -> str:
        r = copy.FREIGHT_REASONS
        if tag == "cheapest":
            return r[tag].format(amount=cost.total, currency=cost.currency)
        if tag == "fastest":
            return r[tag].format(days=q.transit_days)
        if tag == "most_free_days":
            return r[tag].format(days=q.free_days_destination)
        return r[tag].format(amount=adjusted, currency=cost.currency)

    @staticmethod
    def _exclusion_text(
        excluded: QuoteExclusion | None, q: FreightQuote, currency: str | None, target: str | None
    ) -> str | None:
        if excluded is None:
            return None
        r = copy.FREIGHT_REASONS
        if excluded is QuoteExclusion.EXPIRED:
            return r["expired"].format(date=q.valid_until.isoformat() if q.valid_until else "-")
        if excluded is QuoteExclusion.OTHER_CURRENCY:
            return r["other_currency"].format(currency=currency or "-", target=target or "-")
        return r[excluded.value]

    # ================================================================ selection (ADR 0063)

    async def ensure_selectable(self, quote: FreightQuote) -> None:
        """A quote can be chosen when it was received, checked by a person and is still valid."""
        if quote.status not in (
            FreightQuoteStatus.RECEIVED.value,
            FreightQuoteStatus.SELECTED.value,
        ):
            raise ConflictError(copy.FREIGHT["not_received"], details={"code": "not_received"})
        if quote.needs_review:
            raise ConflictError(
                copy.FREIGHT_REASONS["needs_review"], details={"code": "needs_review"}
            )
        if quote.valid_until is not None and quote.valid_until < clock.now().date():
            raise ConflictError(copy.FREIGHT["expired"], details={"code": "expired"})
        if quote.landed_amount is None or quote.landed_currency is None:
            raise ConflictError(copy.FREIGHT_REASONS["no_total"], details={"code": "no_total"})

    async def propose_selection(
        self, quote_id: uuid.UUID, *, expected_version: int | None = None
    ) -> QuoteSelectionResult:
        """Choosing a quote commits money: a `select_freight_quote` decision in Approvals. Once
        approved, the outbox handler marks it selected and drafts the booking request."""
        quote = await self._quote(quote_id, lock=True)
        if expected_version is not None:
            ensure_version(expected_version, quote.version)
        if quote.status == FreightQuoteStatus.BOOKING_REQUESTED.value:
            raise ConflictError(copy.FREIGHT["already_booked"], details={"code": "already_booked"})
        await self.ensure_selectable(quote)
        assert quote.landed_amount is not None
        assert quote.landed_currency is not None
        party = await self._u.freight.parties.get_live(quote.provider_party_id)
        if party is None:
            raise BadRequestError(copy.FREIGHT["provider_not_found"])
        if self._approvals is None:  # pragma: no cover - always wired by deps
            raise RuntimeError("approvals are required to select a quote")
        name = party.display_name or party.legal_name
        lane = f"{quote.origin}-{quote.destination} {quote.container_count} x {quote.equipment}"
        outcome = await self._approvals.propose(
            ProposalCreate(
                automation=AutomationKey.FREIGHT_QUOTES,
                action_type=ActionType.SELECT_FREIGHT_QUOTE,
                summary=copy.FREIGHT["select_summary"].format(name=name, lane=lane)[:300],
                subject_type=SUBJECT,
                subject_id=quote.id,
                recipient_party_id=party.id,
                payload={
                    "quote_id": str(quote.id),
                    "shipment_id": str(quote.shipment_id) if quote.shipment_id else None,
                    "provider_party_id": str(party.id),
                    "lane": lane,
                },
                money=MoneyIn(amount=quote.landed_amount, currency=quote.landed_currency),
                reasoning=Reasoning(
                    trigger=copy.FREIGHT["select_trigger"].format(name=name, lane=lane),
                    reasoning=copy.FREIGHT["booking_reasoning"],
                    if_approved=copy.FREIGHT["if_select_approved"].format(name=name),
                ),
                dedupe_key=f"freight-select:{quote.id}:{quote.version}",
            )
        )
        await self._record(quote, AuditAction.UPDATE, "freight_quote.selection_proposed")
        return QuoteSelectionResult(
            quote=await self.get(quote.id),
            approval_id=outcome.approval.id,
            route=outcome.approval.route,
        )

    async def apply_selection(
        self, quote_id: uuid.UUID, *, approval_id: uuid.UUID | None
    ) -> FreightQuote | None:
        """The approved decision (outbox `approval.select_freight_quote`): idempotent. Another
        quote selected for the same shipment and lane goes back to `received`."""
        quote = await self._u.freight.quotes.get_one(quote_id, lock=True)
        if quote is None:
            raise ConflictError(copy.FREIGHT["quote_not_found"])
        if quote.status in (
            FreightQuoteStatus.SELECTED.value,
            FreightQuoteStatus.BOOKING_REQUESTED.value,
        ):
            return None
        # Under the quote lock, bind dispatch to the exact revision originally proposed.
        decision = await self._u.approvals.approvals.get(approval_id) if approval_id else None
        if (
            decision is None
            or decision.subject_id != quote.id
            or decision.subject_type != SUBJECT
            or (
                decision.dedupe_key != f"freight-select:{quote.id}:{quote.version}"
                and decision.payload.get("quote_version") != quote.version
            )
        ):
            raise ConflictError(
                "The quote changed. Review it and request a new approval.",
                details={"code": "stale_freight_selection"},
            )
        await self.ensure_selectable(quote)
        if quote.shipment_id is not None:
            for other in await self._u.freight.quotes.for_lane(
                origin=quote.origin,
                destination=quote.destination,
                equipment=quote.equipment,
                statuses=(FreightQuoteStatus.SELECTED.value,),
                shipment_id=quote.shipment_id,
            ):
                if other.id != quote.id:
                    other.status = FreightQuoteStatus.RECEIVED.value
                    other.version += 1
        quote.status = FreightQuoteStatus.SELECTED.value
        quote.version += 1
        quote.updated_by = self._ctx.actor_id
        await self._u.freight.quotes.flush()
        await self._record(quote, AuditAction.APPROVE, "freight_quote.selected")
        return quote

    # ================================================================ booking request

    async def booking_request(
        self, quote_id: uuid.UUID, *, expected_version: int | None = None
    ) -> BookingRequestResult:
        quote = await self._quote(quote_id, lock=True)
        if expected_version is not None:
            ensure_version(expected_version, quote.version)
        if quote.status == FreightQuoteStatus.BOOKING_REQUESTED.value:
            raise ConflictError(copy.FREIGHT["already_booked"], details={"code": "already_booked"})
        if quote.status not in (
            FreightQuoteStatus.RECEIVED.value,
            FreightQuoteStatus.SELECTED.value,
        ):
            raise ConflictError(copy.FREIGHT["not_received"], details={"code": "not_received"})
        if quote.needs_review:
            raise ConflictError(
                copy.FREIGHT_REASONS["needs_review"], details={"code": "needs_review"}
            )
        if quote.valid_until is not None and quote.valid_until < clock.now().date():
            raise ConflictError(copy.FREIGHT["expired"], details={"code": "expired"})
        party = await self._u.freight.parties.get_live(quote.provider_party_id)
        if party is None:
            raise BadRequestError(copy.FREIGHT["provider_not_found"])
        contacts = await self._u.freight.freight_parties.email_contacts(party.id)
        if not contacts:
            raise BadRequestError(copy.FREIGHT["no_contact"].format(name=party.legal_name))
        if quote.landed_amount is not None and quote.landed_currency:
            quoted = f"{quote.landed_amount} {quote.landed_currency}"
        else:
            # Preserve distinct payable totals in the draft without inferring an FX rate.
            totals = (await self.get(quote.id)).totals
            if len(totals) < 2:
                raise ConflictError(copy.FREIGHT_REASONS["no_total"], details={"code": "no_total"})
            quoted = " + ".join(f"{t.amount} {t.currency}" for t in totals)
        approval_id = await self._propose_message(
            quote,
            party,
            contacts[0],
            subject=copy.FREIGHT["booking_subject"],
            body=copy.FREIGHT["booking_body"],
            reasoning=copy.FREIGHT["booking_reasoning"],
            if_approved=copy.FREIGHT["if_booking_approved"],
            quoted=quoted,
            dedupe=f"freight-booking:{quote.id}",
        )
        assert self._approvals is not None
        approval = await self._approvals.get(approval_id)
        quote.status = FreightQuoteStatus.BOOKING_REQUESTED.value
        quote.booking_approval_id = approval_id
        quote.version += 1
        quote.updated_by = self._ctx.actor_id
        await self._u.freight.quotes.flush()
        await self._record(quote, AuditAction.UPDATE, "freight_quote.booking_requested")
        return BookingRequestResult(
            quote=await self.get(quote.id), approval_id=approval_id, route=approval.route
        )

    # ================================================================ helpers

    async def _quote(self, quote_id: uuid.UUID, *, lock: bool = False) -> FreightQuote:
        quote = await self._u.freight.quotes.get_one(quote_id, lock=lock)
        if quote is None:
            raise NotFoundError(copy.FREIGHT["quote_not_found"])
        return quote

    async def _check_shipment(self, shipment_id: uuid.UUID) -> None:
        if await self._u.shipments.shipments.get_live(shipment_id) is None:
            raise BadRequestError(copy.SHIPMENT["not_found"], details={"field": "shipment_id"})

    async def _check_refs(self, provider_id: uuid.UUID, shipment_id: uuid.UUID | None) -> None:
        party = await self._u.freight.parties.get_live(provider_id)
        if party is None:
            raise BadRequestError(
                copy.FREIGHT["provider_not_found"], details={"field": "provider_party_id"}
            )
        if not set(party.roles) & {
            PartyRole.FREIGHT_FORWARDER.value,
            PartyRole.SHIPPING_LINE.value,
        }:
            raise BadRequestError(
                copy.FREIGHT["provider_wrong_role"], details={"field": "provider_party_id"}
            )
        if shipment_id is not None:
            await self._check_shipment(shipment_id)

    async def _reads(self, quotes: Sequence[FreightQuote]) -> builtins.list[FreightQuoteRead]:
        lines = await self._u.freight.lines.for_quotes([q.id for q in quotes])
        names = await self._u.shipments.shipments.party_names(
            list({q.provider_party_id for q in quotes})
        )
        out: list[FreightQuoteRead] = []
        for q in quotes:
            rows = lines.get(q.id, [])
            cost = landed_cost([charge_input(r) for r in rows], q.container_count) if rows else None
            side = cost.by_side if cost else {}
            out.append(
                FreightQuoteRead(
                    id=q.id,
                    shipment_id=q.shipment_id,
                    provider_party_id=q.provider_party_id,
                    provider_name=names.get(q.provider_party_id),
                    origin=q.origin,
                    destination=q.destination,
                    equipment=q.equipment,
                    container_count=q.container_count,
                    status=FreightQuoteStatus(q.status),
                    source=FreightQuoteSource(q.source),
                    carrier_name=q.carrier_name,
                    valid_until=q.valid_until,
                    transit_days=q.transit_days,
                    free_days_origin=q.free_days_origin,
                    free_days_destination=q.free_days_destination,
                    per_diem=money_out(q.per_diem_amount, q.per_diem_currency),
                    landed=money_out(q.landed_amount, q.landed_currency),
                    totals=_totals(cost.totals) if cost else [],
                    by_side=SideTotals(
                        freight=_totals(side.get(ChargeSide.FREIGHT, {})),
                        origin=_totals(side.get(ChargeSide.ORIGIN, {})),
                        destination=_totals(side.get(ChargeSide.DESTINATION, {})),
                    ),
                    pricing_issues=list(q.pricing_issues),
                    needs_review=q.needs_review,
                    confidence=q.confidence,
                    evidence=list(q.evidence),
                    source_message_id=q.source_message_id,
                    request_approval_id=q.request_approval_id,
                    booking_approval_id=q.booking_approval_id,
                    received_at=q.received_at,
                    notes=q.notes,
                    lines=[
                        FreightLineRead(
                            line_no=r.line_no,
                            charge_code=ChargeCode(r.charge_code),
                            side=ChargeSide(r.side),
                            basis=ChargeBasis(r.basis),
                            description=r.description,
                            unit_amount=r.unit_amount,
                            quantity=r.quantity,
                            currency=r.currency,
                            amount=r.amount,
                            evidence=r.evidence,
                        )
                        for r in rows
                    ],
                    created_at=q.created_at,
                    version=q.version,
                )
            )
        return out

    async def _record(self, quote: FreightQuote, action: AuditAction, event: str) -> None:
        await self._u.freight.audit.record(
            self._ctx,
            action=action,
            subject_type=SUBJECT,
            subject_id=quote.id,
            summary=f"{event}: {quote.origin}-{quote.destination} {quote.equipment}",
            changes={"status": {"to": quote.status}},
        )
        # Quotes are our costs: the activity feed carries no amounts (ADR 0025 §5).
        await self._u.freight.events.append(
            self._ctx,
            type=event,
            subject_type=SUBJECT,
            subject_id=quote.id,
            payload={
                "origin": quote.origin,
                "destination": quote.destination,
                "equipment": quote.equipment,
                "status": quote.status,
                "shipment_id": str(quote.shipment_id) if quote.shipment_id else None,
            },
        )


def _money(amount: str | None, currency: str | None) -> Money | None:
    if amount is None or currency is None:
        return None
    checked = validate_currency(currency, tradable=True)
    if not checked.ok or checked.value is None:
        return None
    try:
        value = Decimal(amount)
    except InvalidOperation:
        return None
    if not value.is_finite() or value < 0:
        return None
    return Money(value, checked.value)


def _date(value: str | None) -> date | None:
    if value is None:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _clip(value: str | None, size: int) -> str | None:
    return value[:size] if value else None
