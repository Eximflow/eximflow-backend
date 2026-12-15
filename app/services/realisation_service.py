"""Realisation tracking through the tenant's country pack (ADR 0045): payment received → bank
advice (e.g. FIRA) → realisation certificate filed → issued (e.g. e-BRC).

The pack defines the stages. The first stage is recorded when a payment is matched; people record
the rest with the document's reference. When the pack's filing stage is reached the filing data is
drafted on the record for a person to submit; EximFlow never files anything (hard rule 9).
"""

from __future__ import annotations

import builtins
import uuid
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any

from app.core import clock, copy
from app.core.constants import AuditAction, TradeDirection
from app.core.exceptions import ConflictError, NotFoundError, UnprocessableError
from app.core.http import ensure_version
from app.core.payment_constants import CertificateMatch, InvoiceStatus, RealisationStatus
from app.core.tenancy import TenantContext
from app.models.payments import (
    Invoice,
    PaymentAllocation,
    PaymentReceived,
    RealisationCertificate,
    RealisationRecord,
)
from app.models.tenant import Tenant
from app.packs.base import RealisationFacts, RealisationScheme, StageRecorder
from app.packs.registry import get_pack
from app.repositories.payments import PaymentLookups, PaymentRepositories
from app.schemas.pagination import Page
from app.schemas.payments import RealisationOpening, RealisationRead, StageRead, StageRecord
from app.services.payments.certificates import normalise_ref
from app.services.payments.money import fits_minor_unit, fmt
from app.services.payments.shipping_bills import (
    NoShippingBills,
    ShippingBillDirectory,
    single,
)
from app.services.payments_support import (
    REALISATION,
    ShipmentSignals,
    add_months,
    pack_for,
    tenant_today,
)


def _scheme(record: RealisationRecord) -> RealisationScheme | None:
    return get_pack(record.pack_code).realisation


class RealisationService:
    def __init__(
        self,
        ctx: TenantContext,
        repos: PaymentRepositories,
        lookups: PaymentLookups,
        *,
        amounts_visible: bool,
        signals: ShipmentSignals | None = None,
        shipping_bills: ShippingBillDirectory | None = None,
    ) -> None:
        self._ctx = ctx
        self._r = repos
        self._l = lookups
        self._visible = amounts_visible
        self._signals = signals
        self._bills: ShippingBillDirectory = shipping_bills or NoShippingBills()

    async def _tenant(self) -> Tenant | None:
        return await self._l.tenants.get(self._ctx.tenant_id)

    # ================================================================ created by matching

    async def start(
        self,
        tenant: Tenant | None,
        payment: PaymentReceived,
        pairs: Sequence[tuple[PaymentAllocation, Invoice]],
    ) -> builtins.list[uuid.UUID]:
        """One record per allocation when the tenant's pack tracks realisation for the invoice's
        trade direction. Returns the new record ids."""
        pack = pack_for(tenant)
        created: builtins.list[uuid.UUID] = []
        for allocation, invoice in pairs:
            scheme = pack.realisation_for(TradeDirection(invoice.trade_direction))
            if scheme is None:
                continue
            first = scheme.stages[0]
            declaration_ref, declaration_date, declaration_id = await self._declaration(invoice)
            months = scheme.deadline_months_for(invoice.issue_date, invoice.currency)
            record = await self._r.realisation.add(
                RealisationRecord(
                    tenant_id=self._ctx.tenant_id,
                    pack_code=pack.code,
                    invoice_id=invoice.id,
                    payment_id=payment.id,
                    allocation_id=allocation.id,
                    shipment_id=invoice.shipment_id,
                    currency=invoice.currency,
                    amount=allocation.invoice_amount,
                    realised_on=payment.value_date,
                    current_stage=first.code,
                    status=RealisationStatus.OPEN.value,
                    timeline=[
                        self._entry(
                            first.code, payment.value_date, payment.bank_reference, auto=True
                        )
                    ],
                    deadline=add_months(invoice.issue_date, months) if months else None,
                    declaration_ref=declaration_ref,
                    declaration_date=declaration_date,
                    customs_declaration_id=declaration_id,
                    created_by=self._ctx.actor_id,
                    updated_by=self._ctx.actor_id,
                )
            )
            created.append(record.id)
        return created

    async def open_balance(self, data: RealisationOpening) -> RealisationRead:
        """A realisation entry whose payment came before the workspace started (an open-balance
        import, ADR 0114 §3). No payment record: the payment's reference opens the timeline; the
        pack's stages up to `stage` are recorded in order (the last with the reference and date
        given), each marked as an opening balance. The deadline is the pack's for the invoice
        date and currency. What an invoice's opening entries realise never exceeds what was
        settled of it before the import."""
        invoice = await self._r.invoices.get_one(data.invoice_id, lock=True)
        if invoice is None:
            raise NotFoundError(copy.PAYMENTS["invoice_not_found"])
        if invoice.status in (InvoiceStatus.DRAFT.value, InvoiceStatus.CANCELLED.value):
            raise ConflictError(
                copy.OPENING_BALANCES["realisation_invoice_status"],
                details={"code": "realisation_invoice_status"},
            )
        tenant = await self._tenant()
        pack = pack_for(tenant)
        scheme = pack.realisation_for(TradeDirection(invoice.trade_direction))
        if scheme is None:
            raise UnprocessableError(
                copy.OPENING_BALANCES["realisation_not_tracked"].format(
                    direction=invoice.trade_direction
                ),
                details={"code": "realisation_not_tracked"},
            )
        if not fits_minor_unit(data.amount, invoice.currency):
            raise UnprocessableError(
                copy.PAYMENTS["amount_precision"].format(currency=invoice.currency),
                details={"code": "amount_precision"},
            )
        settled_before = invoice.settled_amount - await self._r.allocations.applied_to_invoice(
            invoice.id
        )
        available = settled_before - await self._r.realisation.opening_total(invoice.id)
        if data.amount > available:
            raise ConflictError(
                copy.OPENING_BALANCES["realisation_above_settled"].format(
                    amount=fmt(max(available, Decimal(0)), invoice.currency),
                    number=invoice.ref,
                ),
                details={"code": "realisation_above_settled", "available": format(available, "f")},
            )
        stage = scheme.stage(data.stage)
        if stage is None:
            raise UnprocessableError(
                copy.OPENING_BALANCES["realisation_stage_unknown"].format(stage=data.stage),
                details={"code": "stage_unknown", "stages": [s.code for s in scheme.stages]},
            )
        reached = scheme.index(stage.code)
        if reached == len(scheme.stages) - 1:
            raise ConflictError(
                copy.OPENING_BALANCES["realisation_complete"],
                details={"code": "realisation_complete"},
            )
        declaration_ref, declaration_date, declaration_id = await self._opening_declaration(
            invoice, data
        )
        timeline = [
            {
                **self._entry(scheme.stages[0].code, data.realised_on, data.payment_reference),
                "opening_balance": True,
            }
        ]
        for step in scheme.stages[1 : reached + 1]:
            last = step.code == stage.code
            timeline.append(
                {
                    **self._entry(
                        step.code,
                        (data.stage_date or data.realised_on) if last else data.realised_on,
                        data.stage_reference if last else None,
                    ),
                    "opening_balance": True,
                }
            )
        months = scheme.deadline_months_for(invoice.issue_date, invoice.currency)
        record = await self._r.realisation.add(
            RealisationRecord(
                tenant_id=self._ctx.tenant_id,
                pack_code=pack.code,
                invoice_id=invoice.id,
                payment_id=None,
                allocation_id=None,
                shipment_id=invoice.shipment_id,
                currency=invoice.currency,
                amount=data.amount,
                realised_on=data.realised_on,
                current_stage=stage.code,
                status=RealisationStatus.OPEN.value,
                timeline=timeline,
                deadline=add_months(invoice.issue_date, months) if months else None,
                declaration_ref=declaration_ref,
                declaration_date=declaration_date,
                customs_declaration_id=declaration_id,
                created_by=self._ctx.actor_id,
                updated_by=self._ctx.actor_id,
            )
        )
        if scheme.filing_draft is not None and any(
            s.drafts_filing for s in scheme.stages[1 : reached + 1]
        ):
            record.filing_draft = scheme.filing_draft(
                await self._facts(record, data.stage_reference)
            )
            await self._r.realisation.flush()
        await self._l.audit.record(
            self._ctx,
            action=AuditAction.CREATE,
            subject_type=REALISATION,
            subject_id=record.id,
            summary=f"Realisation of {invoice.ref} imported as an opening balance ({stage.name})",
            changes={
                "amount": {"from": None, "to": format(data.amount, "f")},
                "stage": {"from": None, "to": stage.code},
            },
        )
        await self._l.events.append(
            self._ctx,
            type="realisation.imported",
            subject_type=REALISATION,
            subject_id=record.id,
            payload={
                "stage": stage.code,
                "label": copy.PAYMENT_EVENTS["realisation.imported"],
            },
        )
        if self._signals is not None:
            await self._signals.tracks(record.shipment_id)
        await self._r.realisation.refresh(record)
        return (await self._reads([record], tenant))[0]

    async def _opening_declaration(
        self, invoice: Invoice, data: RealisationOpening
    ) -> tuple[str | None, date | None, uuid.UUID | None]:
        """The declaration an opening entry names, linked to its customs record when exactly one
        live export declaration has that number (and date); else the shipment's, as on a match."""
        if data.declaration_ref is None:
            return await self._declaration(invoice)
        bill = single(await self._bills.find(data.declaration_ref, data.declaration_date))
        if bill is not None:
            return bill.number, bill.filed_on, bill.id
        return data.declaration_ref, data.declaration_date, None

    async def _declaration(
        self, invoice: Invoice
    ) -> tuple[str | None, date | None, uuid.UUID | None]:
        """The export declaration of the invoice's shipment: the one recorded in customs (when the
        shipment has exactly one), else the reference an incentive claim recorded."""
        if invoice.shipment_id is None:
            return None, None, None
        bill = single(await self._bills.for_shipment(invoice.shipment_id))
        if bill is not None:
            return bill.number, bill.filed_on, bill.id
        for claim in await self._r.incentives.for_shipment(invoice.shipment_id):
            if claim.declaration_ref:
                return claim.declaration_ref, claim.declaration_date, claim.customs_declaration_id
        return None, None, None

    def _entry(
        self, stage: str, occurred_on: date, reference: str | None, *, auto: bool = False
    ) -> dict[str, Any]:
        return {
            "stage": stage,
            "occurred_on": occurred_on.isoformat(),
            "reference": reference,
            "recorded_at": clock.now().isoformat(),
            "by": "system" if auto else (str(self._ctx.actor_id) if self._ctx.actor_id else None),
        }

    # ================================================================ people record stages

    async def record_stage(
        self, record_id: uuid.UUID, data: StageRecord, *, expected_version: int | None
    ) -> RealisationRead:
        record = await self._r.realisation.get_one(record_id, lock=True)
        if record is None:
            raise NotFoundError(copy.PAYMENTS["realisation_not_found"])
        if expected_version is not None:
            ensure_version(expected_version, record.version)
        scheme = _scheme(record)
        if record.status == RealisationStatus.CANCELLED.value:
            raise ConflictError(
                copy.REALISATION_STATUS_LABELS["cancelled"],
                details={"code": "realisation_cancelled"},
            )
        if record.status == RealisationStatus.COMPLETE.value or scheme is None:
            raise ConflictError(
                copy.PAYMENTS["realisation_complete"], details={"code": "realisation_complete"}
            )
        stage = scheme.stage(data.stage)
        if stage is None:
            raise UnprocessableError(
                copy.PAYMENTS["stage_unknown"].format(stage=data.stage),
                details={"code": "stage_unknown"},
            )
        if stage.recorded_by is StageRecorder.PAYMENT:
            raise ConflictError(
                copy.PAYMENTS["stage_automatic"].format(stage=stage.name),
                details={"code": "stage_automatic"},
            )
        expected = scheme.stages[scheme.index(record.current_stage) + 1]
        if expected.code != stage.code:
            raise ConflictError(
                copy.PAYMENTS["stage_out_of_order"].format(expected=expected.name),
                details={"code": "stage_out_of_order", "expected": expected.code},
            )
        tenant = await self._tenant()
        occurred = data.occurred_on or tenant_today(tenant)
        if data.declaration_ref is not None:
            record.declaration_ref = data.declaration_ref
        if data.declaration_date is not None:
            record.declaration_date = data.declaration_date
        record.timeline = [*record.timeline, self._entry(stage.code, occurred, data.reference)]
        record.current_stage = stage.code
        if stage.drafts_filing and scheme.filing_draft is not None:
            record.filing_draft = scheme.filing_draft(await self._facts(record, data.reference))
        if scheme.index(stage.code) == len(scheme.stages) - 1:
            record.status = RealisationStatus.COMPLETE.value
            record.completed_at = clock.now()
            await self._link_waiting_certificate(record, scheme, stage.code, data.reference)
        record.version += 1
        record.updated_by = self._ctx.actor_id
        await self._r.realisation.flush()
        await self._l.audit.record(
            self._ctx,
            action=AuditAction.UPDATE,
            subject_type=REALISATION,
            subject_id=record.id,
            summary=f"{stage.name}" + (f" ({data.reference})" if data.reference else ""),
            changes={
                "stage": {
                    "from": scheme.stages[scheme.index(stage.code) - 1].code,
                    "to": stage.code,
                }
            },
        )
        await self._l.events.append(
            self._ctx,
            type="realisation.stage_recorded",
            subject_type=REALISATION,
            subject_id=record.id,
            payload={
                "stage": stage.code,
                "label": copy.PAYMENT_EVENTS["realisation.stage_recorded"],
            },
        )
        if self._signals is not None:
            await self._signals.tracks(record.shipment_id)
        await self._r.realisation.refresh(record)
        return (await self._reads([record], tenant))[0]

    async def _link_waiting_certificate(
        self,
        record: RealisationRecord,
        scheme: RealisationScheme,
        stage: str,
        reference: str | None,
    ) -> None:
        """Recording the certificate stage by hand with the number of an imported certificate
        that waits for a match links the two (the manual twin of matching, ADR 0104)."""
        if reference is None or scheme.certificate is None:
            return
        if stage != scheme.certificate.completes_stage:
            return
        certificate = await self._r.certificates.waiting_by_number(reference)
        if certificate is None or certificate.currency != record.currency:
            return
        record.certificate_id = certificate.id
        certificate.match_status = CertificateMatch.MATCHED.value
        certificate.match_note = None
        certificate.updated_by = self._ctx.actor_id

    # ================================================================ certificates (ADR 0104)

    async def complete_from_certificate(
        self, record: RealisationRecord, certificate: RealisationCertificate
    ) -> None:
        """The certificate proves every step still open on the record: record them (the last
        with the certificate's number and date), fill the shipping bill if missing, complete."""
        scheme = _scheme(record)
        assert scheme is not None
        assert scheme.certificate is not None
        start = scheme.index(record.current_stage) + 1
        entries: builtins.list[dict[str, Any]] = []
        for stage in scheme.stages[start:]:
            last = stage.code == scheme.certificate.completes_stage
            entry = self._entry(
                stage.code,
                certificate.issued_on if last else certificate.realised_on,
                certificate.number if last else None,
            )
            entry["proven_by"] = f"{scheme.certificate.name} {certificate.number}"
            entries.append(entry)
        if record.declaration_ref is None and certificate.declaration_ref is not None:
            record.declaration_ref = certificate.declaration_ref
            record.declaration_date = certificate.declaration_date
        for stage in scheme.stages[start:]:
            if stage.drafts_filing and scheme.filing_draft is not None:
                record.filing_draft = scheme.filing_draft(await self._facts(record, None))
        before = record.current_stage
        record.timeline = [*record.timeline, *entries]
        record.current_stage = scheme.stages[-1].code
        record.status = RealisationStatus.COMPLETE.value
        record.completed_at = clock.now()
        record.certificate_id = certificate.id
        record.version += 1
        record.updated_by = self._ctx.actor_id
        await self._r.realisation.flush()
        await self._l.audit.record(
            self._ctx,
            action=AuditAction.UPDATE,
            subject_type=REALISATION,
            subject_id=record.id,
            summary=f"Completed by {scheme.certificate.name} {certificate.number}",
            changes={
                "stage": {"from": before, "to": record.current_stage},
                "certificate": {"from": None, "to": certificate.number},
            },
        )
        await self._l.events.append(
            self._ctx,
            type="realisation.certified",
            subject_type=REALISATION,
            subject_id=record.id,
            payload={
                "certificate": certificate.number,
                "label": copy.PAYMENT_EVENTS["realisation.certified"],
            },
        )
        if self._signals is not None:
            await self._signals.tracks(record.shipment_id)

    async def fill_declaration(
        self,
        invoice_id: uuid.UUID,
        declaration_ref: str,
        declaration_date: date | None,
        declaration_id: uuid.UUID | None = None,
    ) -> int:
        """Name the shipping bill on the invoice's open realisation records that have none (an
        inward remittance was mapped to both, ADR 0104), with its customs record when known.
        Returns how many changed."""
        changed = 0
        for record in await self._r.realisation.open_for_invoice(invoice_id):
            if record.declaration_ref is not None:
                if (
                    declaration_id is not None
                    and record.customs_declaration_id is None
                    and normalise_ref(record.declaration_ref) == normalise_ref(declaration_ref)
                ):
                    record.customs_declaration_id = declaration_id
                    record.version += 1
                    changed += 1
                continue
            record.declaration_ref = declaration_ref
            record.declaration_date = declaration_date
            record.customs_declaration_id = declaration_id
            record.version += 1
            record.updated_by = self._ctx.actor_id
            changed += 1
        if changed:
            await self._r.realisation.flush()
        return changed

    async def _facts(self, record: RealisationRecord, advice_ref: str | None) -> RealisationFacts:
        invoice = await self._r.invoices.get_one(record.invoice_id)
        assert invoice is not None
        if record.payment_id is None:
            # An opening entry: the payment's reference is on its first timeline entry.
            first = record.timeline[0] if record.timeline else {}
            payment_reference = first.get("reference")
        else:
            payment = await self._r.payments.get_one(record.payment_id)
            assert payment is not None
            payment_reference = payment.bank_reference
        buyer = await self._l.parties.get_live(invoice.customer_id)
        # --- #641 the remittance this payment arrived on (never guessed between unrelated ones).
        mapped = await self._r.remittance_allocations.live_for_invoice_with_remittances(
            record.invoice_id
        )
        chosen = [m for m in mapped if record.payment_id and m[1].payment_id == record.payment_id]
        if not chosen and len({r.id for _, r in mapped}) == 1:
            chosen = mapped
        # One IRM may be mapped in several lines of the invoice: use that IRM's lines together.
        remittance = chosen[0][1] if chosen else None
        lines = [a for a, r in chosen if remittance is not None and r.id == remittance.id]
        mapped_amount = sum((a.amount for a in lines), Decimal(0)) if lines else None
        ports = {a.port_code for a in lines if a.port_code}
        port_conflict = len(ports) > 1
        port_code = next(iter(ports)) if len(ports) == 1 else None
        if port_code is None and not port_conflict and record.customs_declaration_id is not None:
            bill = await self._bills.get(record.customs_declaration_id)
            port_code = bill.port_code if bill is not None else None
        return RealisationFacts(
            invoice_ref=invoice.ref or "",
            invoice_date=invoice.issue_date,
            invoice_currency=invoice.currency,
            invoice_amount=invoice.total_amount,
            realised_amount=record.amount,
            realised_on=record.realised_on,
            payment_reference=payment_reference,
            bank_advice_ref=advice_ref,
            declaration_ref=record.declaration_ref,
            declaration_date=record.declaration_date,
            buyer_name=buyer.legal_name if buyer is not None else "",
            buyer_country=buyer.country if buyer is not None else None,
            port_code=port_code,
            port_code_conflict=port_conflict,
            remittance_reference=remittance.reference if remittance else None,
            remittance_issue_date=remittance.issue_date if remittance else None,
            remittance_date=remittance.remittance_date if remittance else None,
            remittance_currency=remittance.currency if remittance else None,
            remittance_mapped_amount=mapped_amount,
            remittance_bank_code=remittance.bank_code if remittance else None,
            remittance_branch_code=remittance.branch_code if remittance else None,
            remittance_purpose_code=remittance.purpose_code if remittance else None,
        )

    # ================================================================ read

    async def list(
        self,
        *,
        statuses: Sequence[RealisationStatus] | None,
        stage: str | None,
        invoice_id: uuid.UUID | None,
        shipment_id: uuid.UUID | None,
        realisation_id: uuid.UUID | None = None,
        cursor: str | None,
        limit: int | None,
    ) -> Page[RealisationRead]:
        rows, next_cursor = await self._r.realisation.search(
            statuses=[s.value for s in statuses] if statuses else None,
            stage=stage,
            invoice_id=invoice_id,
            shipment_id=shipment_id,
            realisation_id=realisation_id,
            cursor=cursor,
            limit=limit,
        )
        return Page(items=await self._reads(rows, await self._tenant()), next_cursor=next_cursor)

    async def _reads(
        self, rows: Sequence[RealisationRecord], tenant: Tenant | None
    ) -> builtins.list[RealisationRead]:
        today = tenant_today(tenant)
        refs = await self._r.invoices.refs([r.invoice_id for r in rows])
        return [self._read(r, refs.get(r.invoice_id, (None, None))[0], today) for r in rows]

    def _read(self, r: RealisationRecord, invoice_ref: str | None, today: date) -> RealisationRead:
        scheme = _scheme(r)
        done = {e["stage"]: e for e in r.timeline}
        stages = [
            StageRead(
                code=s.code,
                name=s.name,
                recorded_by=s.recorded_by,
                reference_label=s.reference_label,
                done=s.code in done,
                occurred_on=date.fromisoformat(done[s.code]["occurred_on"])
                if s.code in done
                else None,
                reference=done[s.code].get("reference") if s.code in done else None,
            )
            for s in (scheme.stages if scheme else ())
        ]
        current = scheme.stage(r.current_stage) if scheme else None
        next_stage = None
        if scheme and r.status != RealisationStatus.COMPLETE.value:
            idx = scheme.index(r.current_stage)
            next_stage = scheme.stages[idx + 1].code if idx + 1 < len(scheme.stages) else None
        complete = r.status == RealisationStatus.COMPLETE.value
        return RealisationRead(
            id=r.id,
            pack_code=r.pack_code,
            scheme=scheme.name if scheme else None,
            invoice_id=r.invoice_id,
            invoice_ref=invoice_ref,
            payment_id=r.payment_id,
            shipment_id=r.shipment_id,
            currency=r.currency,
            amounts_visible=self._visible,
            amount=r.amount if self._visible else None,
            realised_on=r.realised_on,
            current_stage=r.current_stage,
            current_stage_label=current.name if current else r.current_stage,
            next_stage=next_stage,
            status=RealisationStatus(r.status),
            status_label=copy.REALISATION_STATUS_LABELS[r.status],
            stages=stages,
            deadline=r.deadline,
            deadline_passed=bool(r.deadline and r.deadline < today and not complete),
            declaration_ref=r.declaration_ref,
            declaration_date=r.declaration_date,
            customs_declaration_id=r.customs_declaration_id,
            filing_name=scheme.filing_name if scheme else None,
            filing_draft=r.filing_draft if self._visible else None,
            version=r.version,
        )

    # --- #283 realisation requests
    async def apply_extension(
        self,
        record_ids: Sequence[uuid.UUID],
        deadline: date,
        *,
        occurred_on: date,
        reference: str,
        summary: str,
    ) -> builtins.list[uuid.UUID]:
        """An approved extension of the realisation period (ADR 0375): each open record gets
        `deadline` and a timeline entry `extension_approved` (with the bank's reference); complete
        or cancelled records are left alone. Audited per record, one event each. Returns the ids
        of the records that changed."""
        changed: builtins.list[uuid.UUID] = []
        for record_id in sorted(set(record_ids)):
            record = await self._r.realisation.get_one(record_id, lock=True)
            if record is None or record.status != RealisationStatus.OPEN.value:
                continue
            before = record.deadline
            entry = self._entry("extension_approved", occurred_on, reference)
            entry["deadline"] = deadline.isoformat()
            entry["previous_deadline"] = before.isoformat() if before else None
            record.timeline = [*record.timeline, entry]
            record.deadline = deadline
            record.version += 1
            record.updated_by = self._ctx.actor_id
            await self._r.realisation.flush()
            await self._l.audit.record(
                self._ctx,
                action=AuditAction.UPDATE,
                subject_type=REALISATION,
                subject_id=record.id,
                summary=summary[:300],
                changes={
                    "deadline": {
                        "from": before.isoformat() if before else None,
                        "to": deadline.isoformat(),
                    }
                },
            )
            await self._l.events.append(
                self._ctx,
                type="realisation.extension_approved",
                subject_type=REALISATION,
                subject_id=record.id,
                payload={
                    "deadline": deadline.isoformat(),
                    "label": copy.REALISATION_REQUEST_EVENTS["realisation.extension_approved"],
                },
            )
            changed.append(record.id)
        return changed

    # --- end #283
