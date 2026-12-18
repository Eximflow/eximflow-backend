"""Load the master-data snapshot a generated document is built from (ADR 0052).

Only master data is read: parties with their addresses, products (and their DG data), the sales
order / PI and its lines, the shipment with its lines, containers and contents, the current
booking, and the letter of credit's terms. Nothing comes from message text.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence  # --- #680 Mapping
from dataclasses import dataclass, field, replace  # --- #680 field
from datetime import date
from decimal import Decimal
from typing import Any, Protocol  # --- #680

from app.core import clock, copy
from app.core.compose_constants import ComposeDocType
from app.core.constants import TradeDirection
from app.core.exceptions import ConflictError, NotFoundError, UnprocessableError
from app.core.execution_constants import InsuranceResponsibility
from app.core.quality_constants import ParameterKind
from app.core.rules_constants import RequirementKind
from app.core.shipment_constants import PackingMaterial  # --- #678
from app.models.orders import (
    PurchaseOrder,
    PurchaseOrderLine,
    Quotation,
    QuotationLine,
    SalesOrder,
    SalesOrderLine,
)
from app.models.origin_certificate import OriginCertificate  # --- #686
from app.models.party import Party, PartyAddress
from app.models.product import Product
from app.models.quality import Inspection
from app.models.realisation_request import RealisationRequest  # --- #291
from app.models.shipment import Container, ContainerContent, Shipment, ShipmentLine
from app.packs.base import DeclarationFacts, RealisationRequestKind, request_rule  # --- #291
from app.packs.compose_forms import PackDocument  # --- #680
from app.packs.document_wording import declarations_for
from app.packs.origin import OriginFormSpec, OriginKind, find_form, origin_forms  # --- #686
from app.packs.registry import get_pack  # --- #291
from app.repositories.compose import ComposeRepositories
from app.repositories.realisation_request import RealisationRequestRepository  # --- #291
from app.rules.lc.terms_sheet import LcTermsSheetTerms, printed_clauses
from app.schemas.compose import LabelOptions
from app.services.compose import certificates
from app.services.compose import formatting as fmt  # --- #646
from app.services.compose import labels as catalog
from app.services.compose.context import (
    AddressSnap,
    AdviceSnap,
    AnalysisRowSnap,
    AnalysisSnap,
    BankSnap,
    BillSnap,
    BookingSnap,
    ContainerSnap,
    DeclarationSnap,
    DGSnap,
    EnclosureSnap,
    LCSnap,
    LcTermsClauseSnap,
    LcTermsDocumentSnap,
    LcTermsSnap,
    LineSnap,
    MasterSnapshot,
    OrderTotalsSnap,
    OriginCertificateSnap,  # --- #686
    PackageSnap,
    PackFormItemSnap,  # --- #680
    PackFormRowSnap,
    PackFormSnap,
    PackingTotalsSnap,
    PartySnap,
    RealisationLetterDeclarationSnap,  # --- #291
    RealisationLetterInvoiceSnap,  # --- #291
    RealisationLetterSnap,  # --- #291
    RequirementStatementSnap,
    SignatorySnap,
    TaxIdSnap,
    TransportDocSnap,
    WoodPackagingSnap,  # --- #678
    kg,
)
from app.services.quality.evaluation import ParameterRule
from app.services.quality.formatting import specification_text
from app.services.shipments import packing
from app.services.shipments.execution import row_facts
from app.services.tenant_time import tenant_today

# Documents that tell the buyer where to pay (ADR 0078), and the bill of exchange and covering
# letter that name our bank (ADR 0095).
BANK_DOC_TYPES = frozenset(
    {
        ComposeDocType.PI,
        ComposeDocType.CI,
        ComposeDocType.DRAFT,
        ComposeDocType.LC_COVER,
        # The terms sheet names our bank as the advising bank (ADR 0137).
        ComposeDocType.LC_TERMS,
        ComposeDocType.AD_LETTER,  # --- #680 the letter is addressed to our AD bank
    }
)
# Documents drawn on the buyer or its bank for the invoice value (ADR 0095).
BILL_DOC_TYPES = frozenset({ComposeDocType.DRAFT, ComposeDocType.LC_COVER})
# Documents that take an advance received off the invoice total (ADR 0121): the invoice shows the
# deduction, the bill and the covering letter draw what is left.
ADVANCE_DOC_TYPES = frozenset({ComposeDocType.CI, *BILL_DOC_TYPES})

_ADDRESS_PREFERENCE = ("registered", "billing", "shipping", "pickup", "other")


def pick_address(addresses: Sequence[PartyAddress]) -> PartyAddress | None:
    defaults = [a for a in addresses if a.is_default]
    pool = defaults or list(addresses)
    if not pool:
        return None
    return sorted(
        pool,
        key=lambda a: (
            _ADDRESS_PREFERENCE.index(a.kind) if a.kind in _ADDRESS_PREFERENCE else 99,
            str(a.id),
        ),
    )[0]


def loaded_entity(loaded: Loaded) -> uuid.UUID | None:
    """The legal entity of the record a document is generated from (ADR 0130)."""
    for record in (
        loaded.shipment,
        loaded.sales_order,
        loaded.quotation,
        loaded.purchase_order,
        loaded.realisation_request,  # --- #291
    ):
        if record is not None:
            return record.entity_id
    return None


def _text_lines(text: str) -> list[str]:
    return [line.rstrip() for line in text.splitlines() if line.strip()]


@dataclass(frozen=True)
class Loaded:
    master: MasterSnapshot
    shipment: Shipment | None
    sales_order: SalesOrder | None
    # None for a certificate of analysis not addressed to a customer.
    buyer: Party | None
    locale_hint: str | None
    quotation: Quotation | None = None
    purchase_order: PurchaseOrder | None = None
    # The quality check a certificate of analysis is drafted from (ADR 0135).
    inspection: Inspection | None = None
    # --- #291 the realisation request the letter to the bank is drafted from (ADR 0375)
    realisation_request: RealisationRequest | None = None
    # --- #233 si draft: the version of the shipping instructions draft the SI was loaded with
    # (None: the shipment had no draft yet).
    si_draft_version: int | None = None
    # --- #220 dg declaration: the version of the DG declaration a DGD was loaded with.
    dg_declaration_version: int | None = None


class SnapshotLoader:
    def __init__(self, repos: ComposeRepositories, tenant_id: uuid.UUID) -> None:
        self._r = repos
        self._tenant_id = tenant_id

    # ---------------------------------------------------------------- parties

    async def party(self, party_id: uuid.UUID | None) -> PartySnap | None:
        if party_id is None:
            return None
        party = await self._r.shipments.parties.get_live(party_id)
        if party is None:
            return None
        return await self.party_snap(party)

    async def party_snap(self, party: Party) -> PartySnap:
        address = pick_address(await self._r.addresses.for_party(party.id))
        return PartySnap(
            id=party.id,
            name=party.legal_name,
            country=party.country,
            address=(
                AddressSnap(
                    line1=address.line1,
                    line2=address.line2,
                    city=address.city,
                    region=address.region,
                    postal_code=address.postal_code,
                    country=address.country,
                )
                if address
                else None
            ),
            tax_ids=[
                TaxIdSnap(type=str(t.get("type", "")), value=str(t.get("value", "")))
                for t in party.tax_ids
                if isinstance(t, dict) and t.get("value")
            ],
        )

    async def seller(
        self, shipper_id: uuid.UUID | None, entity_id: uuid.UUID | None = None
    ) -> PartySnap:
        """The shipper party when someone else ships (drop-ship), else the legal entity the
        record belongs to (ADR 0130): the workspace's company profile for the default entity,
        the entity's own profile for the others, with that entity's printable registrations."""
        snap = await self.party(shipper_id)
        if snap is not None:
            return snap
        tenant = await self._r.tenants.get(self._tenant_id)
        assert tenant is not None
        entity = (
            await self._r.entities.get(entity_id)
            if entity_id is not None and self._r.entities is not None
            else None
        )
        own = entity is not None and not entity.is_default
        # The company profile (ADR 0078): legal name, registered address, printable registrations.
        raw = (entity.registered_address if own and entity else tenant.registered_address) or {}
        country = entity.country if own and entity else tenant.country
        address = (
            AddressSnap(
                line1=str(raw["line1"]),
                line2=raw.get("line2"),
                city=str(raw.get("city") or ""),
                region=raw.get("region"),
                postal_code=raw.get("postal_code"),
                country=str(raw.get("country") or country),
            )
            if raw.get("line1")
            else None
        )
        return PartySnap(
            name=entity.legal_name if own and entity else (tenant.legal_name or tenant.name),
            country=country,
            address=address,
            tax_ids=[
                TaxIdSnap(type=r.type_code, value=r.number)
                for r in await self._r.registrations.printable(entity_id=entity_id)
            ],
        )

    async def company_extras(self, doc_type: ComposeDocType, loaded: Loaded) -> Loaded:
        """The default bank account of the document's currency (PI and invoice) and the default
        signatory, from company setup (ADR 0078)."""
        master = loaded.master
        bank = None
        if doc_type in BANK_DOC_TYPES and master.currency:
            # The default account of the record's entity (ADR 0130).
            account = await self._r.bank_accounts.default_for(
                master.currency, entity_id=loaded_entity(loaded)
            )
            if account is not None:
                bank = BankSnap(
                    currency=account.currency,
                    account_holder=account.account_holder,
                    bank_name=account.bank_name,
                    bank_address=account.bank_address,
                    account_number=account.account_number,
                    iban=account.iban,
                    swift_bic=account.swift_bic,
                    routing_code=account.routing_code,
                    routing_type=account.routing_type,
                    ad_code=account.ad_code,
                    intermediary_bank=account.intermediary_bank,
                    intermediary_swift=account.intermediary_swift,
                )
        tenant = await self._r.tenants.get(self._tenant_id)
        signatory = None
        rows = tenant.signatories if tenant is not None else []
        chosen = next((s for s in rows if s.get("is_default")), rows[0] if rows else None)
        if chosen is not None:
            member = chosen.get("membership_id")
            signatory = SignatorySnap(
                name=str(chosen.get("name", "")),
                designation=str(chosen.get("designation", "")),
                membership_id=uuid.UUID(str(member)) if member else None,
            )
        declarations = await self.declarations(doc_type, loaded)
        return replace(
            loaded,
            master=master.model_copy(
                update={"bank": bank, "signatory": signatory, "declarations": declarations}
            ),
        )

    async def declarations(self, doc_type: ComposeDocType, loaded: Loaded) -> list[DeclarationSnap]:
        """What the issuing company's country pack says this document must declare (ADR 0124).
        The company's registrations count only when it issues the document itself (not a
        third-party shipper's goods)."""
        master = loaded.master
        own = loaded.shipment is None or loaded.shipment.shipper_id is None
        registrations: dict[str, str] = {}
        if own:
            for row in await self._r.registrations.live_on(
                master.seller.country, clock.now().date(), entity_id=loaded_entity(loaded)
            ):
                registrations.setdefault(row.type_code, row.number)
        try:
            direction = TradeDirection(master.trade_direction)
        except ValueError:
            direction = TradeDirection.EXPORT
        facts = DeclarationFacts(
            document_type=doc_type.value,
            trade_direction=direction,
            registrations=registrations,
            payment_method=master.payment_method,
            has_lc=master.lc is not None,
        )
        return [
            DeclarationSnap(code=d.code, text=d.text, label=d.label)
            for d in declarations_for(master.seller.country, facts)
        ]

    # ---------------------------------------------------------------- entry points

    async def for_request(
        self,
        doc_type: ComposeDocType,
        *,
        shipment_id: uuid.UUID | None,
        sales_order_id: uuid.UUID | None,
        letterhead_lines: Sequence[str],
        quotation_id: uuid.UUID | None = None,
        purchase_order_id: uuid.UUID | None = None,
        inspection_id: uuid.UUID | None = None,
        language: str = catalog.DEFAULT_LANGUAGE,
        options: LabelOptions | None = None,  # --- #324
        realisation_request_id: uuid.UUID | None = None,  # --- #291
        purpose: str | None = None,  # --- #680 what a pack letter is for
    ) -> Loaded:
        """The snapshot of `doc_type`. Wording the data carries (bill of exchange, certificate
        statements) is in `language`."""
        if doc_type is ComposeDocType.COA or inspection_id is not None:
            if doc_type is not ComposeDocType.COA or inspection_id is None:
                raise ConflictError(
                    copy.QUALITY["coa_wrong_subject"], details={"code": "wrong_subject"}
                )
            loaded = await self.inspection(inspection_id, letterhead_lines)
            return await self.company_extras(doc_type, loaded)
        # --- #291 the letter to the bank has the realisation request as its only subject
        if doc_type is ComposeDocType.REALISATION_REQUEST or realisation_request_id is not None:
            if doc_type is not ComposeDocType.REALISATION_REQUEST or realisation_request_id is None:
                raise ConflictError(
                    copy.REALISATION_REQUESTS["letter_wrong_subject"],
                    details={"code": "wrong_subject"},
                )
            loaded = await self.realisation_request(realisation_request_id, letterhead_lines)
            return await self.company_extras(doc_type, loaded)
        # --- end #291
        offer = doc_type in (ComposeDocType.QUOTATION, ComposeDocType.SUPPLIER_PO)
        if offer or quotation_id is not None or purchase_order_id is not None:
            loaded = await self._offer(doc_type, quotation_id, purchase_order_id, letterhead_lines)
        else:
            loaded = await self._load(
                doc_type,
                shipment_id=shipment_id,
                sales_order_id=sales_order_id,
                letterhead_lines=letterhead_lines,
            )
        loaded = await self.company_extras(doc_type, loaded)
        loaded = await self.pack_form(doc_type, loaded, purpose)  # --- #679 (refuses first), #680
        # Use the same shipment share as the customs invoice before calculating the bank draw.
        if doc_type in ADVANCE_DOC_TYPES and loaded.shipment is not None:
            lines = loaded.master.lines
            if lines and all(line.amount is not None for line in lines):
                totals = await self._order_charges(loaded)
                if totals is not None:
                    loaded = replace(
                        loaded, master=loaded.master.model_copy(update={"totals": totals})
                    )
        loaded = await self.bill_extras(doc_type, loaded, language)
        loaded = await self.document_extras(doc_type, loaded, language)
        loaded = await self.si_draft(doc_type, loaded)  # --- #233
        loaded = await self.dg_declaration(doc_type, loaded)  # --- #220
        loaded = await self.label_extras(doc_type, loaded, options)  # --- #324
        loaded = await self.origin_certificate(doc_type, loaded)  # --- #317
        loaded = await self.origin_statement(doc_type, loaded)  # --- #685
        loaded = await self.insurance_declaration(doc_type, loaded)  # --- #252
        loaded = await self.invoice_tax(doc_type, loaded)  # --- #66
        loaded = await self.shipment_forms(doc_type, loaded)  # --- #646
        loaded = await self.wood_packaging(doc_type, loaded)  # --- #678
        return await self.export_control(doc_type, loaded)  # --- #116

    async def bill_extras(
        self, doc_type: ComposeDocType, loaded: Loaded, language: str = catalog.DEFAULT_LANGUAGE
    ) -> Loaded:
        """The drawing of a bill of exchange / bank covering letter (ADR 0095): tenor and drawee
        from the LC (42C, 42a) when there is one, else from the payment terms and the buyer; the
        payee is our bank; the covering letter lists the shipment's current documents."""
        if doc_type not in BILL_DOC_TYPES or loaded.shipment is None:
            return loaded
        invoice_number, _ = await self._invoice(loaded.shipment.id)
        bill = bill_snapshot(loaded.master, invoice_number, language)
        enclosures: list[EnclosureSnap] = []
        if doc_type is ComposeDocType.LC_COVER:
            requirements = (
                await self._r.lc_documents.for_lc(loaded.shipment.lc_id)
                if loaded.shipment.lc_id and loaded.master.lc
                else []
            )
            enclosures = enclosure_list(
                await self._r.lookups.current_documents(loaded.shipment.id),
                language,
                requirements=requirements,
            )
        return replace(
            loaded,
            master=loaded.master.model_copy(update={"bill": bill, "enclosures": enclosures}),
        )

    async def _invoice(self, shipment_id: uuid.UUID) -> tuple[str | None, date | None]:
        """The number and date of the shipment's current commercial invoice."""
        for doc in await self._r.lookups.current_documents(shipment_id):
            if doc.document_type_code == ComposeDocType.CI.value and doc.doc_number:
                on = doc.issued_on
                if on is None:
                    generated = await self._r.generated.by_document(doc.id)
                    on = generated.doc_date if generated is not None else None
                return doc.doc_number, on
        return None, None

    async def document_extras(
        self, doc_type: ComposeDocType, loaded: Loaded, language: str = catalog.DEFAULT_LANGUAGE
    ) -> Loaded:
        """A beneficiary certificate's statements and a shipment advice's transport document
        (ADR 0124), both from master data only."""
        shipment = loaded.shipment
        # --- #274 Container load plan dispatch (the one line that cannot sit at the end)
        if doc_type is ComposeDocType.CLP and shipment is not None:
            return await self._load_plan_extras(loaded, shipment)
        # --- end #274
        if doc_type not in (ComposeDocType.BC, ComposeDocType.SHIPPING_ADVICE) or shipment is None:
            return loaded
        number, on = await self._invoice(shipment.id)
        update: dict[str, object] = {"invoice_number": number, "invoice_date": on}
        clauses, conditions = await self._lc_clauses(shipment.lc_id)
        if doc_type is ComposeDocType.BC:
            wording = [
                rule.wording
                for rule in await self._r.shipments.buyer_rules.live_for_party(shipment.customer_id)
                if rule.document_type_code == ComposeDocType.BC.value
                and rule.is_active
                and rule.wording
            ]
            cert = certificates.certificate(
                document_clauses=clauses,
                conditions=conditions,
                buyer_wording=wording,
                language=language,
            )
            if cert is None:
                raise ConflictError(
                    copy.COMPOSE["no_certificate_statements"],
                    details={"code": "no_certificate_statements"},
                )
            update["certificate"] = cert
        else:
            code = ComposeDocType.SHIPPING_ADVICE.value
            update["advice"] = AdviceSnap(
                transport_document=await self._transport_document(shipment.id),
                buyer_insures=_buyer_insures(shipment),
                lc_clauses=[c.text for c in (*clauses, *conditions) if code in c.types],
            )
        return replace(loaded, master=loaded.master.model_copy(update=update))

    # --- #324 package labels (ADR 0360)
    async def label_extras(
        self, doc_type: ComposeDocType, loaded: Loaded, options: LabelOptions | None
    ) -> Loaded:
        """The labels of the shipment's latest packing list, laid out per the options and with the
        buyer's own labelling instructions; refused while there is no packing list."""
        from app.services.compose.context import LabelsSnap
        from app.services.compose.labels_sheet import LabelsError, build_labels

        shipment = loaded.shipment
        if doc_type is not ComposeDocType.LABELS or shipment is None:
            return loaded
        opts = options or LabelOptions()
        master = loaded.master
        try:
            labels = build_labels(
                master.packages,
                master.lines,
                per=opts.per,
                package_range=opts.package_range,
                packing_marks=master.packing.shipping_marks if master.packing else None,
            )
        except LabelsError as exc:
            message = copy.LABEL_SHEETS[exc.code].format(**exc.params)
            if exc.code == "no_packing_list":
                raise ConflictError(message, details={"code": exc.code}) from exc
            raise UnprocessableError(message, details={"code": exc.code}) from exc
        rules = await self._r.shipments.buyer_rules.live_for_party(shipment.customer_id)
        own = [r for r in rules if r.document_type_code == ComposeDocType.LABELS.value]
        # The generic fallback prefers the packing list's own rule (the labelling that goes with the
        # goods) over whatever another document's rule says (an invoice's, a certificate's).
        generic = sorted(
            (r for r in rules if r.document_type_code != ComposeDocType.LABELS.value),
            key=lambda r: r.document_type_code != ComposeDocType.PL.value,
        )
        labelling = next(
            (r.labelling.strip() for r in (*own, *generic) if r.labelling and r.labelling.strip()),
            None,
        )
        destination = ", ".join(
            dict.fromkeys(p for p in (master.pod_name or master.pod, master.place_of_delivery) if p)
        )
        snap = LabelsSnap(
            labels=labels,
            per=opts.per,
            labels_per_page=opts.labels_per_page,
            page_size=opts.page_size,
            consignee=master.consignee_lines[0] if master.consignee_lines else master.buyer.name,
            destination=destination,
            buyer_labelling=labelling,
        )
        return replace(loaded, master=master.model_copy(update={"labels": snap}))

    # --- end #324

    async def _load_plan_extras(self, loaded: Loaded, shipment: Shipment) -> Loaded:
        """--- #274 The container load plan (ADR 0356), computed from the packing list the way the
        read endpoint does; refused while there is no packing list."""
        from app.repositories.reference import ContainerTypeRepository
        from app.services.compose.context import ContainerLoadSnap, LoadLineSnap, LoadPlanSnap
        from app.services.load_plan_service import compute_for_shipment

        result = await compute_for_shipment(
            self._r.shipments,
            self._r.product_dg,
            ContainerTypeRepository(self._r.lookups.db),
            shipment,
        )
        if result.packing_list is None:
            raise ConflictError(
                copy.LOAD_PLAN["no_packing_list"], details={"code": "no_packing_list"}
            )
        plan = result.plan
        snap = LoadPlanSnap(
            containers=[
                ContainerLoadSnap(
                    number=c.container_number,
                    size_type=c.size_type,
                    packages=c.packages,
                    gross_weight_kg=c.gross_weight_kg,
                    volume_cbm=c.volume_cbm,
                    max_payload_kg=c.max_payload_kg,
                    internal_volume_cbm=c.internal_volume_cbm,
                    payload_utilisation_pct=c.payload_utilisation_pct,
                    volume_utilisation_pct=c.volume_utilisation_pct,
                    lines=[
                        LoadLineSnap(
                            line_no=x.line_no,
                            description=x.description,
                            packages=x.packages,
                            gross_weight_kg=x.gross_weight_kg,
                            volume_cbm=x.volume_cbm,
                            imdg_class=x.imdg_class,
                        )
                        for x in c.lines
                    ],
                    warnings=[w.detail for w in c.warnings],
                )
                for c in plan.containers
            ],
            unassigned_packages=plan.unassigned_packages,
            warnings=[w.detail for w in plan.warnings],
        )
        return replace(loaded, master=loaded.master.model_copy(update={"load_plan": snap}))

    async def _lc_clauses(
        self, lc_id: uuid.UUID | None
    ) -> tuple[list[certificates.Clause], list[certificates.Clause]]:
        if lc_id is None:
            return [], []
        documents = [
            certificates.Clause(d.position, d.raw_clause, (d.document_type_code,))
            for d in await self._r.lc_documents.for_lc(lc_id)
        ]
        conditions = [
            certificates.Clause(c.position, c.raw_clause, tuple(c.applies_to))
            for c in await self._r.lc_conditions.for_lc(lc_id)
        ]
        return documents, conditions

    async def _transport_document(self, shipment_id: uuid.UUID) -> TransportDocSnap | None:
        """The carrier's (master) transport document, the most advanced one first."""
        rows = await self._r.shipments.transport_documents.for_shipment(shipment_id)
        if not rows:
            return None
        rank = {"released": 0, "issued": 1, "draft_approved": 2, "draft": 3}
        row = sorted(
            rows,
            key=lambda r: (r.level != "master", rank.get(r.status, 9), -r.created_at.timestamp()),
        )[0]
        return TransportDocSnap(
            type_code=row.document_type_code,
            number=row.number,
            issue_date=row.issue_date,
            on_board_date=row.on_board_date,
            status=row.status,
        )

    async def _offer(
        self,
        doc_type: ComposeDocType,
        quotation_id: uuid.UUID | None,
        purchase_order_id: uuid.UUID | None,
        letterhead_lines: Sequence[str],
    ) -> Loaded:
        """A quotation document from its quotation, a supplier PO from its purchase order."""
        if doc_type is ComposeDocType.QUOTATION and quotation_id is not None:
            return await self.quotation(quotation_id, letterhead_lines)
        if doc_type is ComposeDocType.SUPPLIER_PO and purchase_order_id is not None:
            return await self.purchase_order(purchase_order_id, letterhead_lines)
        subject = "quotation" if doc_type is ComposeDocType.QUOTATION else "purchase order"
        if doc_type not in (ComposeDocType.QUOTATION, ComposeDocType.SUPPLIER_PO):
            subject = "shipment or sales order"
        raise ConflictError(
            copy.COMPOSE["wrong_subject"].format(
                name=copy.DOCUMENT_TYPES.get(doc_type.value, doc_type.value).lower(),
                subject=subject,
            )
        )

    # ---------------------------------------------------------------- certificate of analysis

    async def inspection(self, inspection_id: uuid.UUID, letterhead_lines: Sequence[str]) -> Loaded:
        """A certificate of analysis from a completed quality check that passed, or whose failed
        goods a person accepted under a concession (ADR 0135)."""
        q = self._r.quality
        insp = await q.inspections.get_one(inspection_id)
        if insp is None:
            raise NotFoundError(copy.QUALITY["inspection_not_found"])
        if insp.status != "completed":
            raise ConflictError(
                copy.QUALITY["coa_not_completed"], details={"code": "inspection_not_completed"}
            )
        concession = insp.disposition == "accepted" and insp.outcome != "pass"
        if insp.outcome != "pass" and not concession:
            raise ConflictError(copy.QUALITY["coa_failed"], details={"code": "inspection_failed"})
        product = await q.lookups.product(insp.product_id)
        spec = await q.specs.get(insp.spec_id)
        if product is None or spec is None:  # pragma: no cover - foreign keys keep them
            raise NotFoundError(copy.QUALITY["inspection_not_found"])
        results = {r.spec_parameter_id: r for r in await q.results.for_inspection(insp.id)}
        rows: list[AnalysisRowSnap] = []
        for p in await q.parameters.for_spec(spec.id):
            r = results.get(p.id)
            rule = ParameterRule(
                kind=ParameterKind(p.kind),
                unit=p.unit,
                min_value=p.min_value,
                max_value=p.max_value,
                min_inclusive=p.min_inclusive,
                max_inclusive=p.max_inclusive,
                round_to=p.round_to,
                accepted_values=tuple(p.accepted_values),
            )
            if r is None and not p.required:
                continue
            rows.append(
                AnalysisRowSnap(
                    parameter=p.name,
                    method=p.method,
                    unit=p.unit,
                    specification=specification_text(rule),
                    result=r.result_text if r else None,
                    result_unit=r.result_unit if r else None,
                    outcome=r.outcome if r else None,
                )
            )
        agency = None
        if insp.agency_party_id is not None:
            agency = (await q.lookups.parties([insp.agency_party_id])).get(insp.agency_party_id)
        seller = await self.seller(None)
        buyer_party: Party | None = None
        if insp.shipment_id is not None:
            shipment = await self._r.shipments.shipments.get(insp.shipment_id)
            if shipment is not None:
                buyer_party = await self._r.shipments.parties.get(shipment.customer_id)
        buyer = await self.party_snap(buyer_party) if buyer_party is not None else seller
        analysis = AnalysisSnap(
            inspection_ref=insp.ref,
            product_name=product.name,
            sku=product.sku,
            grade=spec.grade,
            spec_revision=spec.revision,
            spec_title=spec.title,
            cas_number=product.cas_number,
            batch_number=insp.batch_number,
            manufactured_on=insp.manufactured_on,
            expires_on=insp.expires_on,
            inspected_on=insp.inspected_on,
            quantity=insp.quantity,
            quantity_unit=insp.quantity_unit,
            tested_by=agency.name if agency else insp.inspector_name,
            rows=rows,
            outcome=insp.outcome,
            concession=insp.disposition_reason if concession else None,
        )
        master = MasterSnapshot(
            subject="inspection",
            seller=seller,
            letterhead_lines=list(letterhead_lines),
            buyer=buyer,
            consignee_lines=[],
            analysis=analysis,
        )
        locale = buyer_party.language if buyer_party is not None else None
        return Loaded(master, None, None, buyer_party, locale, inspection=insp)

    # --- #291 letter to the bank about a realisation request (ADR 0375)
    async def realisation_request(
        self, request_id: uuid.UUID, letterhead_lines: Sequence[str]
    ) -> Loaded:
        """The letter's data from the request: its declarations and invoices (as the request
        recorded them), the reason, what is asked and the pack rule's enclosure list. The bank is
        chosen when the letter is sent, so the letter is addressed to the rule's authority."""
        repo = RealisationRequestRepository(self._r.generated.db)
        request = await repo.get_one(request_id)
        if request is None:
            raise NotFoundError(copy.REALISATION_REQUESTS["not_found"])
        kind = RealisationRequestKind(request.kind)
        rows = (await repo.invoice_rows([request.id]))[request.id]
        invoices = await repo.invoices([r.invoice_id for r in rows])
        links = (await repo.link_rows([request.id]))[request.id]
        records = await repo.records([lk.realisation_id for lk in links])
        pack = get_pack(request.pack_code)
        rule = request_rule(pack.realisation, kind)
        declarations: dict[str, date | None] = {}
        for lk in links:
            record = records.get(lk.realisation_id)
            if record is not None and record.declaration_ref:
                declarations.setdefault(record.declaration_ref, record.declaration_date)
        deadlines = [r.deadline for r in records.values() if r.deadline is not None]
        seller = await self.seller(None, request.entity_id)
        master = MasterSnapshot(
            subject="realisation_request",
            seller=seller,
            letterhead_lines=list(letterhead_lines),
            buyer=seller,
            consignee_lines=[],
            currency=request.currency,
            realisation_letter=RealisationLetterSnap(
                request_ref=request.ref,
                kind=kind.value,
                reason=request.reason,
                currency=request.currency,
                amount=request.amount,
                requested_date=request.requested_date,
                current_deadline=max(deadlines) if deadlines else None,
                outstanding=request.outstanding,
                authority=rule.authority if rule is not None else None,
                letter_template=rule.letter_template if rule is not None else None,
                declarations=[
                    RealisationLetterDeclarationSnap(ref=ref, declared_on=on)
                    for ref, on in declarations.items()
                ],
                invoices=[
                    RealisationLetterInvoiceSnap(
                        ref=invoices[r.invoice_id].ref or "",
                        issue_date=invoices[r.invoice_id].issue_date,
                        currency=invoices[r.invoice_id].currency,
                        total=invoices[r.invoice_id].total_amount,
                        outstanding=r.outstanding_at_request,
                    )
                    for r in rows
                    if r.invoice_id in invoices
                ],
                enclosures=list(rule.required_documents) if rule is not None else [],
            ),
        )
        return Loaded(master, None, None, None, None, realisation_request=request)

    # --- end #291

    # ---------------------------------------------------------------- quotation / supplier PO

    @staticmethod
    def _priced(kind: str, header: Quotation | PurchaseOrder) -> None:
        if header.archived_at is not None:
            raise ConflictError(
                copy.RECORDS["subject_archived"], details={"code": "subject_archived"}
            )
        if header.pricing_status != "complete" or header.total_amount is None:
            raise ConflictError(
                copy.COMPOSE["record_not_priced"].format(
                    kind=kind, missing=", ".join(header.pricing_missing) or "-"
                )
            )

    @staticmethod
    def _totals(header: Quotation | PurchaseOrder) -> OrderTotalsSnap:
        assert header.total_amount is not None
        return OrderTotalsSnap(
            subtotal=header.subtotal_amount,
            discount_total=header.discount_total or None,
            goods=header.goods_amount,
            freight=header.freight_amount,
            insurance=header.insurance_total,
            total=header.total_amount,
        )

    async def _priced_line(self, line: QuotationLine | PurchaseOrderLine) -> LineSnap:
        product = (
            await self._r.shipments.products.get_live(line.product_id)
            if line.product_id is not None
            else None
        )
        return LineSnap(
            line_no=line.line_no,
            description=line.description,
            packing=line.packing if isinstance(line, PurchaseOrderLine) else None,
            hs_code=product.hs_code if product else None,
            quantity=line.quantity,
            unit=line.unit,
            unit_price=line.unit_price,
            discount=line.line_discount or None,
            amount=line.line_total,
            origin_country=product.origin_country if product else None,
            sku=product.sku if product else None,
        )

    async def quotation(self, quotation_id: uuid.UUID, letterhead_lines: Sequence[str]) -> Loaded:
        q = await self._r.lookups.quotation(quotation_id)
        if q is None:
            raise NotFoundError(copy.COMPOSE["quotation_not_found"])
        self._priced("quotation", q)
        buyer_party = await self._r.shipments.parties.get_live(q.customer_id)
        if buyer_party is None:
            raise NotFoundError(copy.COMPOSE["quotation_not_found"])
        buyer = await self.party_snap(buyer_party)
        lines = [await self._priced_line(ln) for ln in await self._r.lookups.quotation_lines(q.id)]
        if not lines:
            raise ConflictError(copy.COMPOSE["record_no_lines"].format(kind="quotation"))
        master = MasterSnapshot(
            subject="quotation",
            trade_direction=q.trade_direction,
            seller=await self.seller(None, q.entity_id),
            letterhead_lines=list(letterhead_lines),
            buyer=buyer,
            consignee_lines=buyer.block(),
            quotation_ref=q.ref,
            quotation_revision=q.revision,
            valid_until=q.valid_until,
            incoterm=q.incoterm,
            incoterm_place=q.incoterm_place,
            payment_terms=q.payment_terms,
            currency=q.currency,
            lines=lines,
            totals=self._totals(q),
        )
        return Loaded(master, None, None, buyer_party, buyer_party.language, quotation=q)

    async def purchase_order(
        self, purchase_order_id: uuid.UUID, letterhead_lines: Sequence[str]
    ) -> Loaded:
        po = await self._r.lookups.purchase_order(purchase_order_id)
        if po is None:
            raise NotFoundError(copy.COMPOSE["purchase_order_not_found"])
        self._priced("purchase order", po)
        supplier = await self._r.shipments.parties.get_live(po.supplier_id)
        if supplier is None:
            raise NotFoundError(copy.COMPOSE["purchase_order_not_found"])
        lines = [
            await self._priced_line(ln) for ln in await self._r.lookups.purchase_order_lines(po.id)
        ]
        if not lines:
            raise ConflictError(copy.COMPOSE["record_no_lines"].format(kind="purchase order"))
        # Only print the selected company location, never the sales order's customer.
        ship_to: list[str] = []
        if po.ship_to_location_id is not None and self._r.locations is not None:
            location = await self._r.locations.get_live(po.ship_to_location_id)
            if location is not None and (
                po.entity_id is None or location.entity_id == po.entity_id
            ):
                address = AddressSnap(
                    line1=location.line1,
                    line2=location.line2,
                    city=location.city,
                    region=location.region,
                    postal_code=location.postal_code,
                    country=location.country,
                )
                ship_to = [location.name, *address.lines()]
        master = MasterSnapshot(
            subject="purchase_order",
            ship_to_lines=ship_to,
            trade_direction=po.trade_direction,
            # The issuer (us, buying) prints as `seller`; the supplier as `buyer` (ADR 0089).
            seller=await self.seller(None, po.entity_id),
            letterhead_lines=list(letterhead_lines),
            buyer=await self.party_snap(supplier),
            consignee_lines=[],
            purchase_order_ref=po.ref,
            cargo_ready_date=po.cargo_ready_date,
            incoterm=po.incoterm,
            incoterm_place=po.incoterm_place,
            payment_terms=po.payment_terms,
            currency=po.currency,
            lines=lines,
            totals=self._totals(po),
        )
        return Loaded(master, None, None, supplier, supplier.language, purchase_order=po)

    async def _load(
        self,
        doc_type: ComposeDocType,
        *,
        shipment_id: uuid.UUID | None,
        sales_order_id: uuid.UUID | None,
        letterhead_lines: Sequence[str],
    ) -> Loaded:
        if shipment_id is not None:
            shipment = await self._r.shipments.shipments.get_live(shipment_id)
            if shipment is None:
                raise NotFoundError(copy.COMPOSE["shipment_not_found"])
            if doc_type is ComposeDocType.PI:
                if shipment.sales_order_id is None:
                    raise ConflictError(copy.COMPOSE["no_pi_number"])
                return await self.sales_order(
                    shipment.sales_order_id, letterhead_lines, shipment=shipment
                )
            return await self.shipment(shipment, doc_type, letterhead_lines)
        assert sales_order_id is not None
        if doc_type is ComposeDocType.LC_TERMS:
            return await self.lc_terms(sales_order_id, letterhead_lines)
        if doc_type is not ComposeDocType.PI:
            raise ConflictError(
                copy.COMPOSE["shipment_required"].format(
                    name=copy.DOCUMENT_TYPES.get(doc_type.value, doc_type.value).lower()
                )
            )
        return await self.sales_order(sales_order_id, letterhead_lines)

    # ---------------------------------------------------------------- sales order / PI

    async def lc_terms(self, sales_order_id: uuid.UUID, letterhead_lines: Sequence[str]) -> Loaded:
        """The LC terms sheet of a sales order (ADR 0137): the order, and the sheet's clauses."""
        sheet = await self._r.lookups.live_lc_terms_sheet(sales_order_id)
        if sheet is None:
            raise ConflictError(copy.LC_TERMS["not_found"], details={"code": "no_terms_sheet"})
        loaded = await self.sales_order(sales_order_id, letterhead_lines, require_pi=False)
        terms = LcTermsSheetTerms.model_validate(sheet.terms)
        snap = LcTermsSnap(
            ref=sheet.ref,
            revision=sheet.revision_no,
            clauses=[
                LcTermsClauseSnap(tag=c.tag, label=c.label, text=c.text)
                for c in printed_clauses(terms, copy.LC_TERMS_FIELD_LABELS)
            ],
            documents=[
                LcTermsDocumentSnap(
                    code=d.code,
                    name=d.name,
                    wording=d.wording,
                    originals=d.originals,
                    copies=d.copies,
                )
                for d in terms.documents
            ],
            conditions=list(terms.additional_conditions),
        )
        return replace(loaded, master=loaded.master.model_copy(update={"lc_terms": snap}))

    async def sales_order(
        self,
        sales_order_id: uuid.UUID,
        letterhead_lines: Sequence[str],
        *,
        shipment: Shipment | None = None,
        require_pi: bool = True,
    ) -> Loaded:
        so = await self._r.lookups.sales_order(sales_order_id)
        if so is None:
            raise NotFoundError(copy.COMPOSE["sales_order_not_found"])
        if require_pi and so.pi_number is None:
            raise ConflictError(copy.COMPOSE["no_pi_number"])
        if so.pricing_status != "complete" or so.total_amount is None:
            raise ConflictError(
                copy.COMPOSE["not_priced"].format(missing=", ".join(so.pricing_missing) or "-")
            )
        buyer_party = await self._r.shipments.parties.get_live(so.customer_id)
        if buyer_party is None:
            raise NotFoundError(copy.COMPOSE["sales_order_not_found"])
        buyer = await self.party_snap(buyer_party)
        lines = [
            await self._order_line(line) for line in await self._r.lookups.sales_order_lines(so.id)
        ]
        if not lines:
            raise ConflictError(copy.COMPOSE["no_lines"])
        consignee_lines: list[str] = buyer.block()
        notify_lines: list[str] = []
        pol = pod = None
        if shipment is not None:
            consignee_lines, notify_lines = await self._consignee_notify(shipment, buyer)
            pol, pod = shipment.pol, shipment.pod
        ports = await self._r.shipments.shipments.ports([p for p in (pol, pod) if p])
        master = MasterSnapshot(
            subject="sales_order" if shipment is None else "shipment",
            trade_direction=so.trade_direction,
            seller=await self.seller(
                shipment.shipper_id if shipment else None,
                shipment.entity_id if shipment else so.entity_id,
            ),
            letterhead_lines=list(letterhead_lines),
            buyer=buyer,
            consignee_lines=consignee_lines,
            notify_lines=notify_lines,
            shipment_ref=shipment.ref if shipment else None,
            sales_order_ref=so.ref,
            pi_number=so.pi_number,
            pi_date=so.pi_date,
            customer_po_number=so.customer_po_number,
            customer_po_date=so.customer_po_date,
            incoterm=so.incoterm,
            incoterm_place=so.incoterm_place,
            payment_terms=so.payment_terms,
            payment_method=so.payment_method,
            currency=so.currency,
            pol=pol,
            pod=pod,
            pol_name=ports[pol].name if pol and pol in ports else None,
            pod_name=ports[pod].name if pod and pod in ports else None,
            lines=lines,
            totals=OrderTotalsSnap(
                subtotal=so.subtotal_amount,
                discount_total=so.discount_total or None,
                goods=so.goods_amount,
                freight=so.freight_amount,
                insurance=so.insurance_total,
                total=so.total_amount,
                advance=so.advance_amount,
            ),
            latest_ship_date=so.latest_ship_date,
            partial_shipment_allowed=so.partial_shipment_allowed,
            transhipment_allowed=so.transhipment_allowed,
        )
        return Loaded(master, shipment, so, buyer_party, buyer_party.language)

    async def _order_line(self, line: SalesOrderLine) -> LineSnap:
        product = await self._r.shipments.products.get_live(line.product_id)
        return LineSnap(
            line_no=line.line_no,
            description=line.description,
            hs_code=product.hs_code if product else None,
            quantity=line.quantity,
            unit=line.unit,
            unit_price=line.unit_price,
            discount=line.line_discount or None,
            amount=line.line_total,
            origin_country=product.origin_country if product else None,
            sku=product.sku if product else None,
        )

    # ---------------------------------------------------------------- shipment

    async def _consignee_notify(
        self, shipment: Shipment, buyer: PartySnap
    ) -> tuple[list[str], list[str]]:
        if shipment.consignee_text:
            consignee = _text_lines(shipment.consignee_text)
        else:
            party = await self.party(shipment.consignee_id)
            consignee = (party or buyer).block()
        notify: list[str] = []
        if shipment.notify_text:
            notify = _text_lines(shipment.notify_text)
        else:
            party = await self.party(shipment.notify_party_id)
            notify = party.block() if party else []
        return consignee, notify

    async def shipment(
        self, shipment: Shipment, doc_type: ComposeDocType, letterhead_lines: Sequence[str]
    ) -> Loaded:
        r = self._r
        rows = await r.shipments.lines.for_shipment(shipment.id)
        if not rows:
            raise ConflictError(copy.COMPOSE["no_lines"])
        buyer_party = await r.shipments.parties.get_live(shipment.customer_id)
        if buyer_party is None:
            raise NotFoundError(copy.COMPOSE["shipment_not_found"])
        buyer = await self.party_snap(buyer_party)
        so = (
            await r.lookups.sales_order(shipment.sales_order_id)
            if shipment.sales_order_id
            else None
        )
        so_lines = await r.lookups.sales_order_lines_by_id(
            [row.sales_order_line_id for row in rows if row.sales_order_line_id]
        )
        currencies = {row.value_currency for row in rows if row.value_currency}
        if len(currencies) > 1:
            raise ConflictError(copy.COMPOSE["mixed_currency"])
        currency = (
            next(iter(currencies), None) or shipment.value_currency or (so.currency if so else None)
        )
        products = await r.lookups.products([row.product_id for row in rows if row.product_id])
        lines = [await self._shipment_line(row, so_lines, products) for row in rows]
        containers = await self._containers(await r.shipments.containers.for_shipment(shipment.id))
        booking_row = await r.shipments.bookings.current_for(shipment.id)
        booking = (
            BookingSnap(
                booking_number=booking_row.booking_number,
                carrier=await self.party(booking_row.carrier_id),
                forwarder=await self.party(booking_row.forwarder_id),
                vessel_name=booking_row.vessel_name,
                voyage_no=booking_row.voyage_no,
                etd=booking_row.etd,
                eta=booking_row.eta,
                si_cutoff=booking_row.si_cutoff,
                vgm_cutoff=booking_row.vgm_cutoff,
                doc_cutoff=booking_row.doc_cutoff,
                cy_cutoff=booking_row.cy_cutoff,
            )
            if booking_row
            else None
        )
        lc = await self._lc(shipment.lc_id) if shipment.lc_id else None
        self._require(doc_type, lines, containers, booking, lc, shipment.payment_method)
        packages: list[PackageSnap] = []
        packing_totals = None
        if doc_type in (ComposeDocType.PL, ComposeDocType.LABELS):
            packages, packing_totals, containers = await self._packing(
                shipment.id, rows, containers
            )
        elif doc_type is ComposeDocType.SI and containers:
            # Keep the shipment's line totals, but reconcile the container rows as on the PL.
            _, _, containers = await self._packing(shipment.id, rows, containers)
        consignee, notify = await self._consignee_notify(shipment, buyer)
        ports = await r.shipments.shipments.ports([p for p in (shipment.pol, shipment.pod) if p])
        advance = (
            await r.lookups.advance_for_shipment(
                so.id,
                currency,
                shipment.id,
                so.subtotal_amount if currency == so.currency else None,
            )
            if doc_type in ADVANCE_DOC_TYPES and so is not None and currency
            else None
        )
        master = MasterSnapshot(
            subject="shipment",
            trade_direction=shipment.trade_direction,
            seller=await self.seller(shipment.shipper_id, shipment.entity_id),
            letterhead_lines=list(letterhead_lines),
            buyer=buyer,
            consignee_lines=consignee,
            notify_lines=notify,
            shipment_ref=shipment.ref,
            sales_order_ref=so.ref if so else None,
            pi_number=so.pi_number if so else None,
            pi_date=so.pi_date if so else None,
            customer_po_number=so.customer_po_number if so else None,
            customer_po_date=so.customer_po_date if so else None,
            incoterm=shipment.incoterm,
            incoterm_place=shipment.incoterm_place,
            payment_terms=so.payment_terms if so else None,
            payment_method=shipment.payment_method,
            currency=currency,
            mode=shipment.mode,
            pol=shipment.pol,
            pod=shipment.pod,
            pol_name=ports[shipment.pol].name if shipment.pol in ports else None,
            pod_name=ports[shipment.pod].name if shipment.pod in ports else None,
            place_of_receipt=shipment.place_of_receipt,
            place_of_delivery=shipment.place_of_delivery,
            origin_country=shipment.origin_country,
            destination_country=shipment.destination_country,
            lines=lines,
            containers=containers,
            booking=booking,
            lc=lc,
            packages=packages,
            packing=packing_totals,
            latest_ship_date=so.latest_ship_date if so else None,
            partial_shipment_allowed=so.partial_shipment_allowed if so else None,
            transhipment_allowed=so.transhipment_allowed if so else None,
            advance_received=advance or None,
            requirement_statements=await self._statements(shipment.id),  # --- #128
        )
        return Loaded(master, shipment, so, buyer_party, buyer_party.language)

    # --- #128 destination requirements (ADR 0285)
    async def _statements(self, shipment_id: uuid.UUID) -> list[RequirementStatementSnap]:
        """The statements the shipment's required statement requirements print (not waived)."""
        rows = await self._r.shipments.requirements.for_shipment(shipment_id, only_required=True)
        return [
            RequirementStatementSnap(
                code=row.document_type_code,
                text=row.statement_text,
                document_types=list(row.statement_documents or []),
            )
            for row in sorted(rows, key=lambda r: r.document_type_code)
            if row.requirement_kind == RequirementKind.STATEMENT
            and row.statement_text
            and row.waived_reason is None
        ]

    # --- end #128

    async def matrix_master(self, shipment: Shipment) -> MasterSnapshot | None:
        """The shipment's master data as documents print it, for comparing documents with it
        (the consistency view, ADR 0125); None while it can't be drafted from (no goods yet,
        goods in several currencies)."""
        try:
            return (await self.shipment(shipment, ComposeDocType.COO, ())).master
        except ConflictError:
            return None

    @staticmethod
    def _require(
        doc_type: ComposeDocType,
        lines: list[LineSnap],
        containers: list[ContainerSnap],
        booking: BookingSnap | None,
        lc: LCSnap | None,
        payment_method: str | None = None,
    ) -> None:
        if (
            doc_type in (ComposeDocType.SI, ComposeDocType.VGM, ComposeDocType.SHIPPING_ADVICE)
            and booking is None
        ):
            raise ConflictError(copy.COMPOSE["no_booking"])
        if doc_type is ComposeDocType.VGM and not containers:
            raise ConflictError(copy.COMPOSE["no_containers"])
        if doc_type is ComposeDocType.DGD and not any(line.dg for line in lines):
            raise ConflictError(copy.COMPOSE["no_dg"])
        # --- #678 the mirror image of the DGD guard: dangerous goods can't be declared non-hazardous
        if doc_type is ComposeDocType.NON_HAZ and any(line.dg for line in lines):
            raise ConflictError(
                copy.SHIPMENT_DOCUMENTS["dangerous_goods_present"],
                details={"code": "dangerous_goods_present"},
            )
        # --- end #678
        # The covering letter goes with an LC presentation or a collection (D/P, D/A, CAD).
        if (
            doc_type is ComposeDocType.LC_COVER
            and lc is None
            and payment_method not in _COLLECTIONS
        ):
            raise ConflictError(copy.COMPOSE["no_lc"])
        if doc_type in (
            ComposeDocType.CI,
            ComposeDocType.LC_COVER,
            ComposeDocType.DRAFT,
            ComposeDocType.CUSTOMS_INV,  # --- #646
        ) and any(line.amount is None for line in lines):
            raise ConflictError(copy.COMPOSE["unvalued_lines"], details={"code": "unvalued_lines"})

    async def _shipment_line(
        self,
        row: ShipmentLine,
        so_lines: dict[uuid.UUID, SalesOrderLine],
        products: dict[uuid.UUID, Product],
    ) -> LineSnap:
        product = products.get(row.product_id) if row.product_id else None
        dg = None
        if product is not None and product.is_dg:
            info = await self._r.product_dg.for_product(product.id)
            if info is not None:
                dg = DGSnap(
                    un_number=info.un_number,
                    proper_shipping_name=info.proper_shipping_name,
                    imdg_class=info.imdg_class,
                    packing_group=info.packing_group,
                    subsidiary_risks=list(info.subsidiary_risks),
                    marine_pollutant=info.marine_pollutant,
                    flash_point_c=info.flash_point_c,
                    ems=info.ems,
                )
        so_line = so_lines.get(row.sales_order_line_id) if row.sales_order_line_id else None
        return LineSnap(
            line_no=row.line_no,
            description=row.description,
            hs_code=row.hs_code or (product.hs_code if product else None),
            quantity=row.quantity,
            unit=row.quantity_unit,
            packages_count=row.packages_count,
            package_type=row.package_type,
            net_weight=row.net_weight,
            gross_weight=row.gross_weight,
            weight_unit=row.weight_unit,
            volume=row.volume,
            volume_unit=row.volume_unit,
            unit_price=so_line.unit_price if so_line else None,
            amount=row.value_amount,
            origin_country=row.origin_country or (product.origin_country if product else None),
            marks=row.marks_and_numbers,
            sku=product.sku if product else None,
            dg=dg,
            customs_description=product.customs_description if product else None,  # --- #324
        )

    async def _containers(self, rows: list[Container]) -> list[ContainerSnap]:
        contents = await self._r.shipments.contents.for_containers([c.id for c in rows])
        by_container: dict[uuid.UUID, list[ContainerContent]] = {}
        for content in contents:
            by_container.setdefault(content.container_id, []).append(content)
        out = []
        for c in rows:
            items = by_container.get(c.id, [])
            units = {i.weight_unit for i in items if i.weight_unit}
            unit = units.pop() if len(units) == 1 else ("KGM" if units else None)

            def total(
                attr: str, items: list[ContainerContent] = items, unit: str | None = unit
            ) -> Decimal | None:
                values = [(getattr(i, attr), i.weight_unit) for i in items]
                if not values or unit is None or any(v is None or u is None for v, u in values):
                    return None
                if unit == "KGM" and len({u for _, u in values}) > 1:
                    return sum((kg(v, u) for v, u in values if v is not None and u), Decimal(0))
                return sum((v for v, _ in values if v is not None), Decimal(0))

            out.append(
                ContainerSnap(
                    id=c.id,
                    number=c.container_number,
                    size_type=c.size_type,
                    seals=list(c.seal_numbers),
                    tare_weight=c.tare_weight,
                    cargo_weight=c.cargo_weight,
                    vgm_weight=c.vgm_weight,
                    weight_unit=c.weight_unit,
                    vgm_method=c.vgm_method,
                    packages_count=sum(i.packages_count for i in items),
                    net_weight=total("net_weight"),
                    gross_weight=total("gross_weight"),
                    content_weight_unit=unit,
                )
            )
        return out

    async def _packing(
        self,
        shipment_id: uuid.UUID,
        lines: Sequence[ShipmentLine],
        containers: list[ContainerSnap],
    ) -> tuple[list[PackageSnap], PackingTotalsSnap | None, list[ContainerSnap]]:
        """The packing list's package ranges and declared totals (ADR 0092), when one exists."""
        pl = await self._r.shipments.packing_lists.for_shipment(shipment_id)
        if pl is None:
            return [], None, containers
        rows = await self._r.shipments.packages.for_list(pl.id)
        by_line = {line.id: line for line in lines}
        numbers = {c.id: c.number for c in containers}
        out: list[PackageSnap] = []
        facts: list[packing.RowTotals] = []
        assigned: dict[uuid.UUID, list[packing.RowTotals]] = {}
        for row in rows:
            t = packing.row_totals(row_facts(row))
            facts.append(t)
            if row.container_id is not None:
                assigned.setdefault(row.container_id, []).append(t)
            line = by_line.get(row.shipment_line_id)
            dims = None
            if row.length is not None and row.width is not None and row.height is not None:
                dims = (
                    f"{_plain(row.length)} x {_plain(row.width)} x {_plain(row.height)}"
                    f" {row.dimension_unit}"
                )
            out.append(
                PackageSnap(
                    package_from=row.package_from,
                    package_to=row.package_to,
                    count=t.count,
                    line_no=line.line_no if line else None,
                    description=line.description if line else None,
                    package_type=row.package_type,
                    marks=row.marks or pl.shipping_marks,
                    batch=row.batch,
                    pallet_no=row.pallet_no,
                    container=numbers.get(row.container_id) if row.container_id else None,
                    quantity=t.quantity,
                    quantity_unit=row.quantity_unit,
                    net_weight_kg=t.net_kg,
                    gross_weight_kg=t.gross_kg,
                    volume_m3=t.volume_m3,
                    dimensions=dims,
                )
            )
        # Stuffing may record just a package count. Complete the summary only
        # where the ranges agree with every recorded figure, in the same unit.
        summaries = containers.copy()
        for index, container in enumerate(containers):
            if container.id is None or container.id not in assigned:
                continue
            totals = packing.totals(assigned[container.id])
            if (
                container.packages_count not in (0, totals.packages)
                or container.content_weight_unit not in (None, "KGM")
                or container.net_weight not in (None, totals.net_kg)
                or container.gross_weight not in (None, totals.gross_kg)
            ):
                continue
            summaries[index] = container.model_copy(
                update={
                    "packages_count": totals.packages,
                    "net_weight": totals.net_kg,
                    "gross_weight": totals.gross_kg,
                    "content_weight_unit": "KGM"
                    if totals.net_kg is not None or totals.gross_kg is not None
                    else None,
                }
            )
        computed = packing.totals(facts)
        declared = PackingTotalsSnap(
            packages=computed.packages,
            net_weight_kg=(
                pl.total_net_weight_kg if pl.total_net_weight_kg is not None else computed.net_kg
            ),
            gross_weight_kg=(
                pl.total_gross_weight_kg
                if pl.total_gross_weight_kg is not None
                else computed.gross_kg
            ),
            volume_m3=pl.total_volume_m3 if pl.total_volume_m3 is not None else computed.volume_m3,
            shipping_marks=pl.shipping_marks,
        )
        return out, declared, summaries

    async def _lc(self, lc_id: uuid.UUID) -> LCSnap | None:
        lc = await self._r.lookups.letter_of_credit(lc_id)
        if lc is None:
            return None
        required = await self._r.lc_documents.for_lc(lc.id)
        return LCSnap(
            lc_number=lc.lc_number,
            issue_date=lc.issue_date,
            issuing_bank=lc.issuing_bank,
            draft_terms=lc.draft_terms,
            drawee=lc.drawee,
            applicant=lc.applicant,
            beneficiary=lc.beneficiary,
            currency=lc.currency,
            amount=lc.amount,
            tolerance_plus_pct=lc.tolerance_plus_pct,
            tolerance_minus_pct=lc.tolerance_minus_pct,
            latest_shipment_date=lc.latest_shipment_date,
            expiry_date=lc.expiry_date,
            expiry_place=lc.expiry_place,
            goods_description=lc.goods_description,
            port_of_loading=lc.port_of_loading,
            port_of_discharge=lc.port_of_discharge,
            presentation_days=lc.presentation_days,
            required_documents=[
                copy.DOCUMENT_TYPES.get(d.document_type_code, d.document_type_code)
                for d in required
            ],
        )

    # --- #646 customs invoice and shipper's letter of instruction (ADR 0710)
    async def shipment_forms(self, doc_type: ComposeDocType, loaded: Loaded) -> Loaded:
        """The customs invoice's reference to the commercial invoice and its charges, and the
        SLI's addressee (the shipment's forwarder, else the booking's) and SI particulars. Every
        other document is as loaded."""
        shipment = loaded.shipment
        if shipment is None or doc_type not in (ComposeDocType.CUSTOMS_INV, ComposeDocType.SLI):
            return loaded
        master = loaded.master
        if doc_type is ComposeDocType.CUSTOMS_INV:
            number, on = await self._invoice(shipment.id)
            update: dict[str, object] = {"invoice_number": number, "invoice_date": on}
            totals = await self._order_charges(loaded)
            if totals is not None:
                update["totals"] = totals
            return replace(loaded, master=master.model_copy(update=update))
        # SLI
        addressee = await self.party(shipment.forwarder_id)
        if addressee is None and master.booking is not None:
            addressee = master.booking.forwarder or master.booking.carrier
        if addressee is None:
            raise ConflictError(
                copy.SHIPMENT_DOCUMENTS["forwarder_required"],
                details={"code": "forwarder_required"},
            )
        from app.repositories.si_draft import SiDraftRepository
        from app.services.si_draft_service import apply_edits

        draft = await SiDraftRepository(self._r.templates.db).for_shipment(shipment.id)
        if draft is not None:
            master = apply_edits(master, dict(draft.edits))
        return replace(loaded, master=master.model_copy(update={"addressee": addressee}))

    async def _order_charges(self, loaded: Loaded) -> OrderTotalsSnap | None:
        """The order's freight, insurance and header discount for the shipment's share of the
        order: as they are when the shipment's lines cover the whole order, else each pro-rated by
        the shipment's share of the order's line value, rounded once to the currency's minor unit
        (ADR 0710). None when there is nothing to show or the currencies differ."""
        order, master = loaded.sales_order, loaded.master
        cur = master.currency
        if order is None or not cur or order.currency != cur:
            return None
        freight, insurance, discount = (
            order.freight_amount or Decimal(0),
            order.insurance_total or Decimal(0),
            order.discount_total or Decimal(0),
        )
        if not (freight or insurance or discount):
            return None
        goods = sum((fmt.round_money(x.amount, cur) for x in master.lines if x.amount), Decimal(0))
        order_value = sum(
            (x.line_total or Decimal(0) for x in await self._r.lookups.sales_order_lines(order.id)),
            Decimal(0),
        )
        if order_value > 0 and goods < order_value:
            # Difference of rounded cumulative shares conserves odd minor units.
            before = Decimal(0)
            if loaded.shipment is not None:
                values = await self._r.lookups.shipment_values(order.id, cur)
                if loaded.shipment.id in values:
                    for sid, value in values.items():
                        if sid == loaded.shipment.id:
                            break
                        before += fmt.round_money(value, cur)
            freight, insurance, discount = (
                fmt.round_money(v * (before + goods) / order_value, cur)
                - fmt.round_money(v * before / order_value, cur)
                for v in (freight, insurance, discount)
            )
        return OrderTotalsSnap(
            subtotal=goods,
            discount_total=discount or None,
            goods=goods,
            freight=freight or None,
            insurance=insurance or None,
            total=goods + freight + insurance - discount,
        )

    # --- end #646

    # --- #678 shipper declarations (ADR 0710)
    async def wood_packaging(self, doc_type: ComposeDocType, loaded: Loaded) -> Loaded:
        """The wood packaging declaration's statement, from the shipment's packing material: no
        wood for `non_wood`, ISPM 15 for `wood_ispm15` and `mixed`; bulk, unknown or unset needs a
        person's choice first (409). The mark details start empty. Every other document is as
        loaded (`wood_packaging` stays None)."""
        shipment = loaded.shipment
        if doc_type is not ComposeDocType.NWPD or shipment is None:
            return loaded
        material = shipment.packing_material
        if material == PackingMaterial.NON_WOOD:
            wood = WoodPackagingSnap(statement="no_wood")
        elif material in (PackingMaterial.WOOD_ISPM15, PackingMaterial.MIXED):
            wood = WoodPackagingSnap(statement="ispm15_treated")
        else:
            raise ConflictError(
                copy.SHIPMENT_DOCUMENTS["packing_material_required"],
                details={"code": "packing_material_required"},
            )
        return replace(loaded, master=loaded.master.model_copy(update={"wood_packaging": wood}))

    # --- end #678 shipper declarations

    # --- #679 pack documents (ADR 0710)
    async def pack_form(
        self,
        doc_type: ComposeDocType,
        loaded: Loaded,
        purpose: str | None = None,  # --- #680
    ) -> Loaded:
        """A pack-only type (EVD...): the form the issuing company's country pack registers, each
        row's value from master data (None: blank, for the person). Refused (422
        `doc_type_not_offered`) for a company in a country whose pack doesn't register it. Every
        other type is as loaded."""
        from app.packs.compose_forms import offered_countries, pack_only_types

        if doc_type.value not in pack_only_types():
            return loaded
        master = loaded.master
        country = master.seller.country
        form = _pack_letter_form(country, doc_type.value, purpose)  # --- #680 with its purpose
        if form is None:
            names = ", ".join(fmt.country_name(c) for c in offered_countries(doc_type.value) or ())
            raise UnprocessableError(
                copy.COMPOSE_PACK_FORMS["doc_type_not_offered"].format(countries=names),
                details={
                    "code": "doc_type_not_offered",
                    "type": doc_type.value,
                    "country": country,
                },
            )
        invoice_number, invoice_date = master.invoice_number, master.invoice_date
        if invoice_number is None and loaded.shipment is not None:
            invoice_number, invoice_date = await self._invoice(loaded.shipment.id)
        bill_number, bill_date, bill_port = await self._shipping_bill(loaded)
        letter = await self.pack_letter(form, loaded, bill_number)  # --- #680 guards, broker, IRMs
        values = form_values(
            master,
            invoice_number=invoice_number,
            invoice_date=invoice_date,
            bill_number=bill_number,
            bill_date=bill_date,
            bill_port=bill_port,
            broker=letter.broker,  # --- #680
        )
        snap = PackFormSnap(
            doc_type=form.doc_type,
            purpose=form.purpose,
            title=form.title,
            rows=[
                PackFormRowSnap(
                    key=row.key, label=row.label, value=values.get(row.key) if row.key else None
                )
                for row in form.rows
            ],
            declaration=form.declaration,
            verified=form.verified,
            addressee=letter.addressee,  # --- #680
            items=letter.items,  # --- #680
        )
        return replace(loaded, master=master.model_copy(update={"pack_form": snap}))

    async def _shipping_bill(self, loaded: Loaded) -> tuple[str | None, date | None, str | None]:
        """The number, date and customs office of the shipment's latest export declaration that
        has a number (not cancelled); all None without one (a draft has no number)."""
        shipment = loaded.shipment
        if shipment is None:
            return None, None, None
        from app.core.customs_constants import CustomsDeclarationStatus
        from app.repositories.customs import CustomsDeclarationRepository

        rows = await CustomsDeclarationRepository(self._r.templates.db).for_shipment(shipment.id)
        filed = [
            d
            for d in rows
            if d.number
            and d.trade_direction == TradeDirection.EXPORT.value
            and d.status != CustomsDeclarationStatus.CANCELLED.value
        ]
        if not filed:
            return None, None, None
        last = filed[-1]
        return last.number, last.declaration_date, last.customs_office

    # --- end #679

    # --- #680 CB_AUTH and AD_LETTER (ADR 0710)
    async def pack_letter(
        self, form: PackDocument, loaded: Loaded, bill_number: str | None
    ) -> PackLetter:
        """A pack letter's addressee and table, and the guards that refuse it (409): the letter of
        authority needs the shipment's customs broker; a bill-submission or EDPMS-closure letter
        needs the shipping bill number; an IRM letter needs a remittance mapped to the shipment
        (its active allocations, reversed ones left out). Any other pack document: nothing."""
        shipment = loaded.shipment
        if form.doc_type == ComposeDocType.CB_AUTH.value:
            broker = await self.party(shipment.cha_id if shipment is not None else None)
            if broker is None:
                raise ConflictError(
                    copy.COMPOSE_PACK_LETTERS["customs_broker_required"],
                    details={"code": "customs_broker_required"},
                )
            return PackLetter(broker=broker, addressee=broker.block())
        if form.doc_type != ComposeDocType.AD_LETTER.value:
            return PackLetter()
        bank = loaded.master.bank
        addressee = (
            [bank.bank_name, *_text_lines(bank.bank_address or "")] if bank is not None else []
        )
        if form.purpose in ("bill_submission", "edpms_closure") and not bill_number:
            raise ConflictError(
                copy.COMPOSE_PACK_LETTERS["shipping_bill_required"],
                details={"code": "shipping_bill_required"},
            )
        if form.purpose != "irm_realisation":
            return PackLetter(addressee=addressee)
        rows = (
            await self._r.lookups.remittance_allocations_for_shipment(shipment.id)
            if shipment is not None
            else []
        )
        if not rows:
            raise ConflictError(
                copy.COMPOSE_PACK_LETTERS["no_remittance_allocated"],
                details={"code": "no_remittance_allocated"},
            )
        items = [
            PackFormItemSnap(
                reference=remittance.reference,
                date=remittance.remittance_date,
                currency=remittance.currency,
                amount=allocation.amount,
                declaration_ref=allocation.declaration_ref,
                port_code=allocation.port_code,
            )
            for allocation, remittance in rows
        ]
        return PackLetter(addressee=addressee, items=items)

    # --- end #680

    # --- #233 si draft (ADR 0353)
    async def si_draft(self, doc_type: ComposeDocType, loaded: Loaded) -> Loaded:
        """The shipping instructions print the shipment's draft: master data with the person's
        corrections over it. Every other document, and an SI nobody edited, is as loaded."""
        if doc_type is not ComposeDocType.SI or loaded.shipment is None:
            return loaded
        from app.repositories.si_draft import SiDraftRepository
        from app.services.si_draft_service import apply_edits

        draft = await SiDraftRepository(self._r.templates.db).for_shipment(loaded.shipment.id)
        # Dispatch prefers the shipment forwarder over the booking forwarder.
        if loaded.shipment.forwarder_id:
            party = await self.party(loaded.shipment.forwarder_id)
            loaded = replace(loaded, master=loaded.master.model_copy(update={"addressee": party}))
        if draft is None:
            return loaded
        master = apply_edits(loaded.master, dict(draft.edits))
        return replace(loaded, master=master, si_draft_version=draft.version)

    # --- end #233

    # --- #220 dg declaration (ADR 0352)
    async def dg_declaration(self, doc_type: ComposeDocType, loaded: Loaded) -> Loaded:
        """A DGD prints the shipment's DG declaration over the products' DG data, and only a
        complete one: else 409 `dg_declaration_incomplete {missing}`. The row stays locked until
        the drafting commits, so the declaration marked final is the one printed."""
        if doc_type is not ComposeDocType.DGD or loaded.shipment is None:
            return loaded
        from app.repositories.dg_declaration import DgDeclarationRepository
        from app.services.dg_declaration_service import (
            PrintedLine,
            declaration_snapshot,
            incomplete,
        )

        shipment = loaded.shipment
        master = loaded.master
        row = await DgDeclarationRepository(self._r.templates.db).for_shipment(
            shipment.id, lock=True
        )
        # Pair each printed line with its shipment line by line number (unique per shipment),
        # never by position: an earlier loader step may reorder or filter `master.lines`.
        line_ids = {
            shipment_line.line_no: shipment_line.id
            for shipment_line in await self._r.shipments.lines.for_shipment(shipment.id)
        }
        printed = [
            PrintedLine(
                line_ids[snap_line.line_no], snap_line.line_no, snap_line.dg.proper_shipping_name
            )
            for snap_line in master.lines
            if snap_line.dg is not None and snap_line.line_no in line_ids
        ]
        numbers = {c.id: c.number for c in master.containers if c.id is not None}
        contents = await self._r.shipments.contents.for_containers(list(numbers))
        holding: dict[uuid.UUID, list[str]] = {}
        for content in contents:
            number = numbers.get(content.container_id)
            held = holding.setdefault(content.shipment_line_id, [])
            if number and number not in held:
                held.append(number)
        snap, missing = declaration_snapshot(row, printed, holding)
        if missing:
            raise incomplete(missing)
        assert row is not None  # a missing row lacks every required field
        return replace(
            loaded,
            master=master.model_copy(update={"dg_declaration": snap}),
            dg_declaration_version=row.version,
        )

    # --- end #220

    # --- #317 origin certificates (ADR 0359)
    async def origin_certificate(self, doc_type: ComposeDocType, loaded: Loaded) -> Loaded:
        """The CoO data sheet prints the shipment's latest certificate of origin not cancelled
        (form, agreement, issuing body, numbers, lines with origin and criteria). Every other
        document, and a shipment without one, is as loaded."""
        if doc_type is not ComposeDocType.COO or loaded.shipment is None:
            return loaded
        from app.repositories.origin_certificate import (
            OriginCertificateLineRepository,
            OriginCertificateLookups,
            OriginCertificateRepository,
        )
        from app.services.compose.context import OriginCertificateLineSnap, OriginCertificateSnap

        db = self._r.templates.db
        cert = await OriginCertificateRepository(db).latest_not_cancelled(loaded.shipment.id)
        if cert is None:
            return loaded
        lines = await OriginCertificateLineRepository(db).views([cert.id])
        body = cert.issuing_body_party_id
        names = await OriginCertificateLookups(db).party_names({body} if body else set())
        snap = OriginCertificateSnap(
            kind="preferential" if cert.kind == "preferential" else "non_preferential",
            form_code=cert.form_code,
            form_name=cert.form_name,
            agreement_code=cert.agreement_code,
            issuing_body=names.get(body) if body else None,
            exporting_country=cert.exporting_country,
            importing_country=cert.importing_country,
            status=cert.status,
            applied_on=cert.applied_on,
            application_ref=cert.application_ref,
            certificate_no=cert.certificate_no,
            issued_on=cert.issued_on,
            lines=[
                OriginCertificateLineSnap(
                    line_no=x.line_no,
                    description=x.description,
                    hs_code=x.hs_code,
                    origin_country=x.origin_country,
                    origin_criterion=x.origin_criterion,
                )
                for x in lines
            ],
        )
        # --- #686 the form's invoice box: the shipment's current commercial invoice
        spec = self._origin_form_with_boxes(snap, cert)
        if spec is not None:
            number, on = await self._invoice(loaded.shipment.id)
            with_invoice = loaded.master.model_copy(
                update={"invoice_number": number, "invoice_date": on}
            )
            snap = self._origin_form_layout(snap, cert, with_invoice)
        # --- end #686
        master = loaded.master.model_copy(update={"origin_certificate": snap})
        return replace(loaded, master=master)

    # --- end #317

    # --- #686 preferential CoO draft (ADR 0713 "Draft print and criteria")
    @staticmethod
    def _origin_form_with_boxes(
        snap: OriginCertificateSnap, cert: OriginCertificate
    ) -> OriginFormSpec | None:
        """The certificate's listed form when it prints as a layout: preferential, with boxes,
        not self-certified."""
        if snap.kind != "preferential":
            return None
        spec = find_form(
            origin_forms(cert.exporting_country, cert.importing_country),
            cert.form_code,
            OriginKind.PREFERENTIAL,
            cert.agreement_code,
        )
        if spec is None or spec.self_certified or not spec.boxes:
            return None
        return spec

    @staticmethod
    def _origin_form_layout(
        snap: OriginCertificateSnap, cert: OriginCertificate, master: MasterSnapshot
    ) -> OriginCertificateSnap:
        """The certificate with its form's boxes and one item per certificate line, when it is
        preferential and the form (from the exporting country's pack) lists boxes. Lines pair
        with the shipment's by number, never by position. Otherwise the certificate as it is, and
        the CoO prints as before."""
        from app.services.compose.context import OriginBoxSnap, OriginItemSnap

        spec = SnapshotLoader._origin_form_with_boxes(snap, cert)
        if spec is None:
            return snap

        def joined(*parts: str) -> str:
            return " ".join(p for p in parts if p)

        shipment_lines = {x.line_no: x for x in master.lines}
        fob = (master.incoterm or "").strip().upper() == "FOB" and bool(master.currency)
        items: list[OriginItemSnap] = []
        for n, x in enumerate(snap.lines, start=1):
            sl = shipment_lines.get(x.line_no)
            weight: str | None = None
            packages = ""
            if sl is not None:
                if sl.gross_weight is not None:
                    weight = joined(fmt.plain(sl.gross_weight), sl.weight_unit or "")
                else:
                    weight = joined(fmt.plain(sl.quantity), sl.unit)
                packages = joined(
                    str(sl.packages_count) if sl.packages_count is not None else "",
                    sl.package_type or "",
                )
            items.append(
                OriginItemSnap(
                    item_no=n,
                    line_no=x.line_no,
                    marks=sl.marks if sl is not None else None,
                    packages_description=joined(packages, x.description),
                    hs_code=x.hs_code,
                    origin_criterion=x.origin_criterion,
                    quantity_gross_weight=weight,
                    fob_value=(
                        joined(master.currency, fmt.money(sl.amount, master.currency))
                        if fob and sl is not None and sl.amount is not None and master.currency
                        else None
                    ),
                )
            )
        invoice = joined(
            master.invoice_number or "",
            fmt.iso_date(master.invoice_date) if master.invoice_date else "",
        )
        booking = master.booking
        transport = [
            joined(
                master.mode or "",
                (booking.vessel_name or "") if booking else "",
                (booking.voyage_no or "") if booking else "",
            ),
            " \u2192 ".join(p for p in (master.pol or "", master.pod or "") if p),
        ]
        declaration = spec.declaration
        # What each box key resolves to. A key with no source here (the producer, the importer,
        # third-party invoicing and the like) and a box without a key print empty.
        values: dict[str, list[str]] = {
            "exporter": master.seller.block() if master.seller is not None else [],
            "consignee": list(master.consignee_lines),
            # The importer of record is the consignee; the buyer when there is none. The exporter
            # corrects the draft where they differ.
            "importer": list(master.consignee_lines) or master.buyer.block(),
            "transport": [line for line in transport if line],
            "port_of_loading": [master.pol] if master.pol else [],
            "port_of_discharge": [master.pod] if master.pod else [],
            "departure_date": (
                [fmt.iso_date(booking.etd)] if booking is not None and booking.etd else []
            ),
            "invoice_number_date": [invoice] if invoice else [],
            "importing_country": [fmt.country_name(cert.importing_country)],
            "origin_country": [fmt.country_name(cert.exporting_country)],
            "exporter_declaration": declaration.splitlines() if declaration else [],
        }
        boxes = [
            OriginBoxSnap(no=b.no, label=b.label, key=b.key, value=values.get(b.key or "", []))
            for b in spec.boxes
        ]
        return snap.model_copy(update={"boxes": boxes, "items": items, "declaration": declaration})

    # --- end #686

    # --- #252 insurance declarations (ADR 0354 "Declarations")
    async def insurance_declaration(self, doc_type: ComposeDocType, loaded: Loaded) -> Loaded:
        """The INS prints the shipment's live insurance declaration: policy number, insurer,
        clauses, certificate number (once issued), insured value and premium. Every other
        document, and a shipment without one, is as loaded (the INS then prints the 110 % default
        as before)."""
        if doc_type is not ComposeDocType.INS or loaded.shipment is None:
            return loaded
        from app.repositories.insurance_declaration import InsuranceDeclarationRepository
        from app.schemas.insurance import MarineTerms
        from app.services.compose.context import InsuranceDeclarationSnap

        repo = InsuranceDeclarationRepository(self._r.templates.db)
        decl = await repo.live_for_shipment(loaded.shipment.id)
        if decl is None:
            return loaded
        policy = (await repo.policies([decl.policy_id])).get(decl.policy_id)
        if policy is None or policy.marine is None:
            return loaded
        marine = MarineTerms.model_validate(policy.marine)
        snap = InsuranceDeclarationSnap(
            ref=decl.ref,
            policy_no=policy.policy_no,
            insurer=policy.insurer_name,
            clauses=[c.value for c in marine.clauses],
            status=decl.status,
            certificate_no=decl.certificate_no,
            currency=decl.currency,
            cif_value=decl.cif_amount,
            uplift_pct=decl.uplift_pct,
            insured_value=decl.insured_amount,
            premium=decl.premium_amount,
        )
        master = loaded.master.model_copy(update={"insurance_declaration": snap})
        return replace(loaded, master=master)

    # --- end #252

    # --- #66 invoice legends (ADR 0230 "Findings", 0281)
    async def invoice_tax(self, doc_type: ComposeDocType, loaded: Loaded) -> Loaded:
        """A CI or PI prints its invoice's tax treatment legend and e-invoice reference. An
        invoice with a treatment drops the declarations its legend supersedes, so the document
        carries one endorsement. Other documents, and a CI or PI whose invoice can't be told
        (none, or several), print as before."""
        if doc_type not in INVOICE_TAX_DOC_TYPES:
            return loaded
        from app.packs.document_wording import without_superseded
        from app.packs.registry import get_pack
        from app.repositories.payments import InvoiceFilters, InvoiceRepository
        from app.services.compose.context import invoice_tax_snap

        if doc_type is ComposeDocType.CI:
            if loaded.shipment is None:
                return loaded
            where = InvoiceFilters(statuses=_LIVE_INVOICE, shipment_id=loaded.shipment.id)
        else:
            if loaded.sales_order is None:
                return loaded
            where = InvoiceFilters(statuses=_LIVE_INVOICE, sales_order_id=loaded.sales_order.id)
        db = self._r.templates.db
        rows, _ = await InvoiceRepository(db).search(where, cursor=None, limit=50)
        pi_number = loaded.sales_order.pi_number if loaded.sales_order is not None else None
        invoice = printed_invoice(doc_type, rows, pi_number=pi_number)
        if invoice is None:
            return loaded
        master = loaded.master
        # The invoice's seller pack: its legal entity's country (ADR 0130), as invoice-tax reads it.
        entity = (
            await self._r.entities.get(invoice.entity_id)
            if self._r.entities is not None and invoice.entity_id is not None
            else None
        )
        tax = invoice_tax_snap(
            get_pack(entity.country if entity is not None else master.seller.country),
            snapshot=invoice.tax_treatment,
            treatment_code=invoice.tax_treatment_code,
            on=invoice.issue_date,
            e_invoice_scheme=invoice.e_invoice_scheme,
            e_invoice_reference=invoice.e_invoice_reference,
            e_invoice_qr=invoice.e_invoice_qr,
        )
        if tax is None:
            return loaded
        update: dict[str, object] = {"invoice_tax": tax}
        if tax.replaces_declarations and master.declarations is not None:
            # Two packs on purpose: the legend is the invoice entity's pack's (the one invoice-tax
            # chose and snapshotted the treatment from), while the skip set must come from the
            # pack that built `master.declarations` (`declarations()` uses `seller.country`), as
            # it filters exactly those codes (a code from another pack would never match). The
            # two differ only when the document's seller isn't the invoice's entity (a drop-ship
            # shipper, or a default entity in another country than the workspace's).
            update["declarations"] = list(
                without_superseded(master.seller.country, master.declarations)
            )
        return replace(loaded, master=master.model_copy(update=update))

    # --- end #66

    # --- #116 export-control legend (ADR 0284)
    async def export_control(self, doc_type: ComposeDocType, loaded: Loaded) -> Loaded:
        """A CI (the shipment's lines) or PI (the order's lines) prints, for each line whose
        product is listed under a regime of the seller's pack that names a legend treatment, the
        code as classified, and that treatment's legend once (the US DCS). Other documents, and
        records with no such line, print as before."""
        if doc_type not in INVOICE_TAX_DOC_TYPES:
            return loaded
        from app.repositories.export_control_decisions import ExportControlLookups
        from app.repositories.export_controls import ExportControlClassificationRepository
        from app.services.compose.context import ExportControlLineSnap, ExportControlSnap
        from app.services.export_controls import evaluation

        db = self._r.templates.db
        lookups = ExportControlLookups(db)
        master = loaded.master
        country = await lookups.entity_country(loaded_entity(loaded)) or master.seller.country
        # The workspace's day, as the checks count it (a regime in force from midnight local).
        on = tenant_today(await self._r.tenants.get(self._tenant_id))
        regimes = [r for r in evaluation.seller_regimes(country, on) if r.legend_treatment]
        if not regimes:
            return loaded
        if doc_type is ComposeDocType.CI and loaded.shipment is not None:
            rows = await lookups.shipment_lines(loaded.shipment.id)
            products = {r.line_no: r.product_id for r in rows}
        elif loaded.sales_order is not None:
            order_rows = await lookups.order_lines(loaded.sales_order.id)
            products = {r.line_no: r.product_id for r in order_rows}
        else:
            return loaded
        wanted = sorted({p for p in products.values() if p is not None})
        by_product = await ExportControlClassificationRepository(db).for_products(wanted)
        listed = {
            (c.product_id, c.regime): c.code
            for cs in by_product.values()
            for c in cs
            if not c.not_listed and c.code
        }
        lines: list[ExportControlLineSnap] = []
        legends: list[str] = []
        for line in sorted(master.lines, key=lambda ln: ln.line_no):
            product_id = products.get(line.line_no)
            for regime in regimes:
                code = listed.get((product_id, regime.code)) if product_id else None
                if code is None:
                    continue
                lines.append(
                    ExportControlLineSnap(line_no=line.line_no, regime=regime.code, code=code)
                )
                treatment = evaluation.legend_treatment(country, regime, on)
                if treatment is not None and treatment.legend and treatment.legend not in legends:
                    legends.append(treatment.legend)
        if not lines:
            return loaded
        snap = ExportControlSnap(legend=" ".join(legends) or None, lines=lines)
        return replace(loaded, master=master.model_copy(update={"export_control": snap}))

    # --- end #116

    # --- #685 REX statements on origin (ADR 0713 "REX statements on origin")
    async def origin_statement(self, doc_type: ComposeDocType, loaded: Loaded) -> Loaded:
        """The CI prints the exporter's statement on origin when the shipment's latest certificate
        of origin not cancelled is on a form its pack lists as self-certified: the form's
        official text with `{REX}` = the record's legal entity's REX number in force today (of
        the exporting country, ADR 0130) and `{CRITERION}` = the lines' criteria. Every other
        document, and a shipment without such a statement (or without a live REX number), is as
        loaded; a recorded statement its pack no longer offers is logged (ids only) and dropped."""
        if doc_type is not ComposeDocType.CI or loaded.shipment is None:
            return loaded
        from app.core.logging import get_logger
        from app.packs.origin import (
            OriginKind,
            criterion_text,
            fill_statement,
            find_form,
            is_statement_form,
            origin_forms,
        )
        from app.repositories.origin_certificate import (
            OriginCertificateLineRepository,
            OriginCertificateRepository,
        )
        from app.services.compose.context import OriginStatementSnap

        db = self._r.templates.db
        cert = await OriginCertificateRepository(db).latest_not_cancelled(loaded.shipment.id)
        if cert is None:
            return loaded
        spec = find_form(
            origin_forms(cert.exporting_country, cert.importing_country),
            cert.form_code,
            OriginKind(cert.kind),
            cert.agreement_code,
        )
        if spec is None and is_statement_form(cert.form_code):
            # A recorded statement the pack no longer offers (its window closed): not printed.
            get_logger("compose.origin_statement").info(
                "origin_statement_not_offered",
                tenant_id=str(self._tenant_id),
                certificate_id=str(cert.id),
                form_code=cert.form_code,
            )
        if spec is None or not spec.self_certified or spec.declaration is None:
            return loaded
        rex = next(
            (
                r.number
                for r in await self._r.registrations.live_on(
                    cert.exporting_country, clock.now().date(), entity_id=loaded_entity(loaded)
                )
                if r.type_code == "REX"
            ),
            None,
        )
        if rex is None:
            return loaded
        lines = await OriginCertificateLineRepository(db).views([cert.id])
        criteria = [(x.line_no, x.origin_criterion) for x in lines if x.origin_criterion]
        snap = OriginStatementSnap(
            form_code=spec.code,
            agreement_code=spec.agreement_code,
            rex_number=rex,
            text=fill_statement(spec.declaration, rex=rex, criterion=criterion_text(criteria)),
        )
        return replace(loaded, master=loaded.master.model_copy(update={"origin_statement": snap}))

    # --- end #685


def _plain(value: Decimal) -> str:
    return format(value.normalize(), "f")


# ---------------------------------------------------------------- bills of exchange (ADR 0095)

# Payment methods where the bank collects against documents (URC 522).
_COLLECTIONS = frozenset({"dp", "da", "cad"})
_SIGHT_METHODS = frozenset({None, "lc_sight", "dp", "cad", "advance", "open_account", "mixed"})
_COLLECTION_TERMS = {
    "dp": "D/P",
    "da": "D/A",
    "cad": "CAD",
    "lc_sight": "LC",
    "lc_usance": "LC",
}
# Order and default counts of documents sent to the bank (a person may change them).
_ENCLOSURE_ORDER = (
    "DRAFT",
    "CI",
    "PL",
    "BL",
    "SWB",
    "AWB",
    "COO",
    "COO_PREF",
    "INS",
    "BC",
    "SHIPPING_ADVICE",
)
# A shipment advice goes to the bank as a copy (the original went to the buyer).
_ENCLOSURE_COUNTS: dict[str, tuple[int, int]] = {
    "DRAFT": (2, 0),
    "BL": (3, 3),
    "SHIPPING_ADVICE": (0, 1),
}
_NOT_ENCLOSED = frozenset({"LC_COVER", "OTHER", "SI", "VGM", "BKG", "BL_DRAFT"})


def _buyer_insures(shipment: Shipment) -> bool:
    return shipment.insurance_responsibility == InsuranceResponsibility.BUYER.value


def _lines(text: str | None) -> list[str]:
    return [line.strip() for line in (text or "").splitlines() if line.strip()]


def bill_snapshot(
    master: MasterSnapshot,
    invoice_number: str | None,
    language: str = catalog.DEFAULT_LANGUAGE,
) -> BillSnap:
    """Tenor, drawee, payee and instructions from master data only, worded in `language`."""

    def t(key: str, **values: object) -> str:
        return catalog.text(language, f"bill.{key}", **values)

    lc = master.lc
    method = master.payment_method
    at_sight = t("at_sight")
    drawn_under: str | None
    if lc is not None:
        tenor = (lc.draft_terms or at_sight).upper()
        drawee = _lines(lc.drawee) or _lines(lc.issuing_bank) or master.buyer.block()
        issued = t("dated", date=lc.issue_date.isoformat()) if lc.issue_date else ""
        issuer = _lines(lc.issuing_bank)
        bank = t("issued_by", bank=issuer[0]) if issuer else ""
        drawn_under = f"{t('drawn_under_lc', number=lc.lc_number)}{issued}{bank}"
    else:
        tenor = at_sight if method in _SIGHT_METHODS else (master.payment_terms or "").upper()
        drawee = master.buyer.block()
        drawn_under = t("against_invoice", number=invoice_number) if invoice_number else None
    payee = t("to_order_of", bank=master.bank.bank_name.upper()) if master.bank else t("ourselves")
    terms = _COLLECTION_TERMS.get(method or "")
    instructions: list[str] = []
    if terms == "D/P":
        instructions.append(t("deliver_dp"))
    elif terms == "D/A":
        instructions.append(t("deliver_da"))
    elif terms == "CAD":
        instructions.append(t("deliver_cad"))
    if terms in ("D/P", "D/A", "CAD"):
        instructions += [t("urc"), t("charges"), t("advise")]
    elif terms == "LC":
        instructions.append(t("examine_lc"))
    instructions.append(t("credit_proceeds"))
    return BillSnap(
        tenor=tenor or at_sight,
        drawee_lines=drawee,
        payee=payee,
        drawn_under=drawn_under,
        collection_terms=terms,
        instructions=instructions,
    )


def document_name(code: str, language: str = catalog.DEFAULT_LANGUAGE) -> str:
    """A document type's printed name in `language` (the catalog), else the registry's."""
    names = catalog.labels(language).get("document_types", {})
    name = names.get(code)
    return str(name) if name else copy.DOCUMENT_TYPES.get(code, code)


class _Requirement(Protocol):
    @property
    def document_type_code(self) -> str: ...
    @property
    def originals(self) -> int | None: ...
    @property
    def copies(self) -> int | None: ...


def enclosure_list(
    documents: Sequence[object],
    language: str = catalog.DEFAULT_LANGUAGE,
    *,
    requirements: Sequence[_Requirement] = (),
) -> list[EnclosureSnap]:
    """The shipment's current documents, bill first, in the order banks expect them."""
    out: list[EnclosureSnap] = []
    for doc in documents:
        code = str(getattr(doc, "document_type_code", ""))
        if not code or code in _NOT_ENCLOSED:
            continue
        originals, copies = _ENCLOSURE_COUNTS.get(code, (1, 2))
        for term in requirements:
            if term.document_type_code == code and (
                term.originals is not None or term.copies is not None
            ):
                originals, copies = term.originals or 0, term.copies or 0
                break
        number = getattr(doc, "doc_number", None)
        out.append(
            EnclosureSnap(
                type_code=code,
                name=document_name(code, language),
                number=str(number) if number else None,
                originals=originals,
                copies=copies,
            )
        )

    def rank(e: EnclosureSnap) -> tuple[int, str, str]:
        order = _ENCLOSURE_ORDER.index(e.type_code) if e.type_code in _ENCLOSURE_ORDER else 99
        return order, e.type_code, e.number or ""

    return sorted(out, key=rank)


# --- #66 invoice legends
from app.core.payment_constants import InvoiceKind, InvoiceStatus  # noqa: E402
from app.models.payments import Invoice  # noqa: E402

INVOICE_TAX_DOC_TYPES = frozenset({ComposeDocType.CI, ComposeDocType.PI})
_LIVE_INVOICE = tuple(s.value for s in InvoiceStatus if s is not InvoiceStatus.CANCELLED)


def printed_invoice(
    doc_type: ComposeDocType, rows: Sequence[Invoice], *, pi_number: str | None = None
) -> Invoice | None:
    """The invoice record a CI (the shipment's commercial invoice) or PI (the order's proforma)
    prints, from the record's invoices not cancelled: a PI's own number first; else the one
    issued invoice; else, with none issued, the one draft. None when it can't be told."""
    kind = InvoiceKind.COMMERCIAL if doc_type is ComposeDocType.CI else InvoiceKind.PROFORMA
    live = [r for r in rows if r.kind == kind and r.status != InvoiceStatus.CANCELLED]
    if pi_number and doc_type is ComposeDocType.PI:
        named = [r for r in live if r.ref == pi_number]
        if len(named) == 1:
            return named[0]
    issued = [r for r in live if r.status != InvoiceStatus.DRAFT]
    pool = issued or live
    return pool[0] if len(pool) == 1 else None


# --- end #66


# --- #679 pack documents (ADR 0710): the value of each form key, from master data.
def form_values(
    master: MasterSnapshot,
    *,
    invoice_number: str | None,
    invoice_date: date | None,
    bill_number: str | None,
    bill_date: date | None,
    bill_port: str | None,
    broker: PartySnap | None = None,  # --- #680 the shipment's customs broker (CB_AUTH)
) -> dict[str, str | None]:
    """`{FORM_VALUE_KEYS key: printed value or None}`; amounts and dates through the compose
    formatters. A key with no value in master data is None (the row prints blank)."""
    from app.services.compose.context import goods_total

    def ids(kind: str) -> str | None:
        found = [t.value for t in master.seller.tax_ids if t.type.upper() == kind]
        return ", ".join(found) or None

    def block(party: PartySnap | None) -> str | None:
        return "\n".join(party.block()) if party is not None else None

    def number_and_date(number: str | None, on: date | None) -> str | None:
        if not number:
            return None
        return f"{number}, {fmt.iso_date(on)}" if on is not None else number

    total = goods_total(master)
    cur = master.currency
    descriptions = list(dict.fromkeys(line.description for line in master.lines))
    hs_codes = list(dict.fromkeys(line.hs_code for line in master.lines if line.hs_code))
    incoterm = " ".join(x for x in (master.incoterm, master.incoterm_place) if x) or None
    return {
        "exporter.name_address": block(master.seller),
        "exporter.iec": ids("IEC"),
        "exporter.gstin": ids("GSTIN"),
        "exporter.pan": ids("PAN"),
        "buyer.name_address": block(master.buyer),
        "consignee.name_address": "\n".join(master.consignee_lines) or None,
        "invoice.number": invoice_number,
        "invoice.date": fmt.iso_date(invoice_date) or None,
        "invoice.currency": cur,
        "invoice.total": fmt.money(total, cur) if total is not None and cur else None,
        "invoice.number_and_date": number_and_date(invoice_number, invoice_date),
        "shipping_bill.number": bill_number,
        "shipping_bill.date": fmt.iso_date(bill_date) or None,
        "shipping_bill.port": bill_port,
        "shipping_bill.number_and_date": number_and_date(bill_number, bill_date),
        "incoterm": incoterm,
        "payment_terms": master.payment_terms,
        "pol": " ".join(x for x in (master.pol, master.pol_name) if x) or None,
        "pod": " ".join(x for x in (master.pod, master.pod_name) if x) or None,
        "destination_country": fmt.country_name(master.destination_country) or None,
        "goods.description": "; ".join(descriptions) or None,
        "goods.hs_codes": ", ".join(hs_codes) or None,
        "shipment.ref": master.shipment_ref,
        **_letter_values(master, broker),  # --- #680
    }


# --- end #679


# --- #680 CB_AUTH and AD_LETTER (ADR 0710)
@dataclass(frozen=True)
class PackLetter:
    """What a pack letter adds to its form: the customs broker (CB_AUTH), the addressee's lines
    and the IRM table (AD_LETTER irm_realisation)."""

    broker: PartySnap | None = None
    addressee: list[str] = field(default_factory=list)
    items: list[PackFormItemSnap] = field(default_factory=list)


def _pack_letter_form(
    country: str | None, doc_type: str, purpose: str | None
) -> PackDocument | None:
    """The pack document of `country` for `doc_type` and `purpose`; None when the country's pack
    doesn't register the type (422 `doc_type_not_offered`). Where it does: a type with purposes
    needs one of them (422 `purpose_required` / `purpose_unknown`), a type without refuses one
    (422 `purpose_not_supported`)."""
    from app.packs.compose_forms import offered_in, pack_document, purposes

    if not offered_in(country, doc_type):
        return None
    allowed = purposes(country, doc_type)
    if allowed:
        if purpose is None:
            raise UnprocessableError(
                copy.COMPOSE_PACK_LETTERS["purpose_required"].format(purposes=", ".join(allowed)),
                details={"code": "purpose_required", "type": doc_type, "purposes": list(allowed)},
            )
        if purpose not in allowed:
            raise UnprocessableError(
                copy.COMPOSE_PACK_LETTERS["purpose_unknown"].format(
                    purpose=purpose, purposes=", ".join(allowed)
                ),
                details={
                    "code": "purpose_unknown",
                    "type": doc_type,
                    "purpose": purpose,
                    "purposes": list(allowed),
                },
            )
    elif purpose is not None:
        raise purpose_not_supported(doc_type, purpose)
    return pack_document(country, doc_type, purpose)


def purpose_not_supported(doc_type: str, purpose: str) -> UnprocessableError:
    """422 `purpose_not_supported`: a purpose given for a type that has none."""
    return UnprocessableError(
        copy.COMPOSE_PACK_LETTERS["purpose_not_supported"],
        details={"code": "purpose_not_supported", "type": doc_type, "purpose": purpose},
    )


def _letter_values(master: MasterSnapshot, broker: PartySnap | None) -> dict[str, str | None]:
    """The broker and bank keys. The broker's licence has no home in party data yet (India's pack
    has no tax-id type for it), so its row prints blank for the person to fill. The account
    number prints in full, as the invoice's bank block prints it."""
    bank = master.bank
    return {
        "broker.name_address": "\n".join(broker.block()) if broker is not None else None,
        "broker.licence": None,
        "bank.name_address": (
            "\n".join([bank.bank_name, *_text_lines(bank.bank_address or "")])
            if bank is not None
            else None
        ),
        "bank.ad_code": bank.ad_code if bank is not None else None,
        "bank.account_number": bank.account_number if bank is not None else None,
    }


def stored_purpose(context: Mapping[str, Any]) -> str | None:
    """The purpose a stored document was drafted for (`master.pack_form.purpose`), so a refresh
    loads the same letter."""
    form = (context.get("master") or {}).get("pack_form") or {}
    purpose = form.get("purpose")
    return purpose if isinstance(purpose, str) else None


# --- end #680
