"""Editable shipping instructions (SHP-13, ADR 0353).

The SI a forwarder turns into the bill of lading is master data plus a person's corrections. One
draft per shipment stores only the corrections (`edits`); a read merges them over what master data
says today, so a later change to the shipment still shows through where nobody edited. The SI
document (compose) prints the merged values; generating it records which `version` it was drafted
from, and sending it records the message.

Order of answers on a write: the shipment (404), the version (412), the values (422
`si_field_invalid`). A value equal to what master data says removes the edit; `null` on an
optional field is an edit that clears it.
"""

from __future__ import annotations

import uuid
from typing import Any, Final

from app.core import clock, copy
from app.core.compose_constants import ComposeDocType
from app.core.constants import AuditAction
from app.core.diff import changes_between
from app.core.exceptions import NotFoundError, UnprocessableError
from app.core.execution_constants import BlForm, FreightTerms, TransportDocumentType
from app.core.http import ensure_version
from app.core.tenancy import TenantContext
from app.models.shipment import Shipment
from app.models.si_draft import ShippingInstructionDraft
from app.repositories.compose import ComposeRepositories
from app.repositories.si_draft import SiDraftRepository
from app.schemas.si_draft import (
    EDITABLE_FIELDS,
    ShippingInstructionsRead,
    ShippingInstructionsWrite,
    SiCargoRow,
    SiContainerRow,
    SiStatus,
    SiValue,
)
from app.services.compose.context import MasterSnapshot, SiParticularsSnap
from app.services.compose.loader import SnapshotLoader
from app.validators.units import convert

SUBJECT = "shipment"
T = copy.SI_DRAFT

# Fields master data always has; they can be changed but not cleared.
REQUIRED: Final = frozenset({"shipper", "consignee", "transport_document_type"})
# Fields that are the multi-line block of a party as printed on the bill of lading: blank lines
# are dropped, like the blocks master data builds.
PARTY_FIELDS: Final = frozenset({"shipper", "consignee", "notify", "also_notify"})
ONE_LINE: Final = frozenset({"freight_payable_at", "place_of_receipt", "place_of_delivery"})
MAX_LENGTH: Final[dict[str, int]] = {
    "shipper": 1000,
    "consignee": 1000,
    "notify": 1000,
    "also_notify": 1000,
    "freight_payable_at": 200,
    "place_of_receipt": 200,
    "place_of_delivery": 200,
    "shipping_marks": 1000,
    "lc_clauses": 4000,
    "special_instructions": 2000,
}
COUNT_FIELDS: Final = frozenset({"originals_count", "copies_count"})
# Incoterms under which the seller pays the main carriage (the SI template's freight row).
PREPAID_INCOTERMS: Final = frozenset({"CFR", "CIF", "CPT", "CIP", "DAP", "DPU", "DDP"})
_DOCUMENT_BY_MODE: Final[dict[str, TransportDocumentType]] = {
    "air": TransportDocumentType.AWB,
    "road": TransportDocumentType.CMR,
    "rail": TransportDocumentType.CIM,
}


# ---------------------------------------------------------------- pure helpers


def _invalid(field: str, problem: str, **values: object) -> UnprocessableError:
    label = copy.SI_FIELD_LABELS[field]
    return UnprocessableError(
        T["invalid"].format(field=label, problem=T[problem].format(**values)),
        details={"code": "si_field_invalid", "field": field},
    )


def normalise(field: str, value: object) -> SiValue:
    """The value as stored and printed, or 422 `si_field_invalid {field}`."""
    if value is None:
        if field in REQUIRED:
            raise _invalid(field, "empty")
        return None
    if field in COUNT_FIELDS:
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 9:
            raise _invalid(field, "count")
        return value
    if isinstance(value, (TransportDocumentType, BlForm, FreightTerms)):
        return value.value
    if not isinstance(value, str):  # pragma: no cover - the schema types every field
        raise _invalid(field, "characters")
    if any(ord(c) < 32 and c not in "\n\r\t" for c in value):
        raise _invalid(field, "characters")
    lines = [line.rstrip() for line in value.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    if field in PARTY_FIELDS:
        lines = [line.strip() for line in lines if line.strip()]
    text = "\n".join(lines).strip()
    if field in ONE_LINE and "\n" in text:
        raise _invalid(field, "one_line")
    if len(text) > MAX_LENGTH.get(field, 200):
        raise _invalid(field, "too_long", limit=MAX_LENGTH.get(field, 200))
    if not text:
        if field in REQUIRED:
            raise _invalid(field, "empty")
        return None
    return text


def master_values(master: MasterSnapshot, shipping_marks: str | None) -> dict[str, SiValue]:
    """What master data says for every editable field. The SI document's party and route blocks
    are built by the compose loader; this reads the snapshot it built."""
    freight: str | None = None
    if master.incoterm:
        paid = master.incoterm in PREPAID_INCOTERMS
        freight = (FreightTerms.PREPAID if paid else FreightTerms.COLLECT).value
    mode = (master.mode or "").lower()
    return {
        "shipper": "\n".join(master.seller.block()),
        "consignee": "\n".join(master.consignee_lines),
        "notify": "\n".join(master.notify_lines) or None,
        "also_notify": None,
        "transport_document_type": _DOCUMENT_BY_MODE.get(mode, TransportDocumentType.BL).value,
        "bl_form": None,
        "originals_count": None,
        "copies_count": None,
        "freight_terms": freight,
        "freight_payable_at": None,
        "place_of_receipt": master.place_of_receipt or None,
        "place_of_delivery": master.place_of_delivery or None,
        "shipping_marks": shipping_marks or None,
        "lc_clauses": None,
        "special_instructions": None,
    }


def _lines(value: SiValue) -> list[str]:
    return str(value).split("\n") if value else []


def apply_edits(master: MasterSnapshot, edits: dict[str, Any]) -> MasterSnapshot:
    """The master snapshot with a draft's edits applied, for the SI document. Edited consignee,
    notify and places replace the snapshot's own values; the rest travels in `si`. With no edits
    the snapshot is returned as it was, so an SI nobody edited renders exactly as before."""
    if not edits:
        return master
    update: dict[str, Any] = {}
    if "consignee" in edits:
        update["consignee_lines"] = _lines(edits["consignee"])
    if "notify" in edits:
        update["notify_lines"] = _lines(edits["notify"])
    for key in ("place_of_receipt", "place_of_delivery"):
        if key in edits:
            update[key] = edits[key]
    particulars = SiParticularsSnap(
        shipper_lines=_lines(edits["shipper"]) if "shipper" in edits else None,
        also_notify_lines=_lines(edits.get("also_notify")),
        transport_document_type=edits.get("transport_document_type"),
        bl_form=edits.get("bl_form"),
        originals_count=edits.get("originals_count"),
        copies_count=edits.get("copies_count"),
        freight_terms=edits.get("freight_terms"),
        freight_payable_at=edits.get("freight_payable_at"),
        shipping_marks_lines=_lines(edits.get("shipping_marks")),
        lc_clauses_lines=_lines(edits.get("lc_clauses")),
        special_instructions_lines=_lines(edits.get("special_instructions")),
    )
    if particulars != SiParticularsSnap():
        update["si"] = particulars
    return master.model_copy(update=update)


def status_of(draft: ShippingInstructionDraft) -> SiStatus:
    if draft.drafted_version != draft.version:
        return SiStatus.DRAFT
    if draft.sent_message_id is not None:
        return SiStatus.SENT
    return SiStatus.DRAFTED


# ---------------------------------------------------------------- hooks (compose and send)


async def record_drafted(
    drafts: SiDraftRepository,
    ctx: TenantContext,
    *,
    shipment_id: uuid.UUID,
    version: int | None,
    document_id: uuid.UUID,
    generated_document_id: uuid.UUID,
    doc_number: str,
) -> None:
    """The SI document was drafted from draft `version` (None: there was no draft yet)."""
    draft = await drafts.ensure(
        shipment_id, tenant_id=ctx.tenant_id, actor_id=ctx.actor_id, lock=True
    )
    # Only a different document has not been sent yet: generating again with nothing changed
    # returns the same document, and that one may well have gone out.
    if draft.document_id != document_id:
        draft.sent_message_id = None
        draft.sent_at = None
    draft.document_id = document_id
    draft.generated_document_id = generated_document_id
    draft.doc_number = doc_number
    draft.drafted_version = version if version else draft.version
    await drafts.flush()


async def record_sent(
    drafts: SiDraftRepository,
    *,
    shipment_id: uuid.UUID,
    document_id: uuid.UUID,
    message_id: uuid.UUID,
) -> None:
    """The SI document went out in a message. Only the document the draft was drafted into
    counts: sending an older one leaves the draft as it is."""
    draft = await drafts.for_shipment(shipment_id, lock=True)
    if draft is None or draft.drafted_version != draft.version or draft.document_id != document_id:
        return
    draft.sent_message_id = message_id
    draft.sent_at = clock.now()
    await drafts.flush()


# ---------------------------------------------------------------- service


class SiDraftService:
    def __init__(
        self, ctx: TenantContext, drafts: SiDraftRepository, repos: ComposeRepositories
    ) -> None:
        self._ctx = ctx
        self._drafts = drafts
        self._r = repos

    async def get(self, shipment_id: uuid.UUID) -> ShippingInstructionsRead:
        shipment = await self._shipment(shipment_id)
        draft = await self._ensure(shipment.id)
        return await self._read(shipment, draft)

    async def put(
        self,
        shipment_id: uuid.UUID,
        data: ShippingInstructionsWrite,
        *,
        expected_version: int,
    ) -> ShippingInstructionsRead:
        shipment = await self._shipment(shipment_id)
        draft = await self._ensure(shipment.id, lock=True)
        ensure_version(expected_version, draft.version)
        master, marks = await self._master(shipment)
        base = master_values(master, marks)
        before = dict(draft.edits)
        edits = dict(before)
        for field in EDITABLE_FIELDS:
            if field not in data.model_fields_set:
                continue
            value = normalise(field, getattr(data, field))
            if value == base[field]:
                edits.pop(field, None)
            else:
                edits[field] = value
        changed = [f for f in EDITABLE_FIELDS if before.get(f, _MISSING) != edits.get(f, _MISSING)]
        if changed:
            old = {**base, **before}
            new = {**base, **edits}
            draft.edits = edits
            draft.version += 1
            draft.updated_by = self._ctx.actor_id
            await self._drafts.flush()
            await self._drafts.refresh(draft)
            labels = ", ".join(copy.SI_FIELD_LABELS[f] for f in changed)
            await self._r.audit.record(
                self._ctx,
                action=AuditAction.UPDATE,
                subject_type=SUBJECT,
                subject_id=shipment.id,
                summary=T["audit_updated"].format(fields=labels)[:500],
                changes=changes_between(old, new, fields=changed),
            )
            await self._r.events.append(
                self._ctx,
                type="shipment.si_updated",
                subject_type=SUBJECT,
                subject_id=shipment.id,
                payload={"ref": shipment.ref, "fields": changed, "version": draft.version},
            )
        return await self._read(shipment, draft, master=(master, marks))

    # ------------------------------------------------------------ steps

    async def _shipment(self, shipment_id: uuid.UUID) -> Shipment:
        shipment = await self._r.shipments.shipments.get_live(shipment_id)
        if shipment is None:
            raise NotFoundError(copy.SHIPMENT["not_found"])
        return shipment

    async def _ensure(
        self, shipment_id: uuid.UUID, *, lock: bool = False
    ) -> ShippingInstructionDraft:
        return await self._drafts.ensure(
            shipment_id, tenant_id=self._ctx.tenant_id, actor_id=self._ctx.actor_id, lock=lock
        )

    async def _master(self, shipment: Shipment) -> tuple[MasterSnapshot, str | None]:
        """The shipment as the SI document would print it from master data (the compose loader's
        own party, route and booking building), and the packing list's shipping marks."""
        # PL shares the SI container summaries and also works before a booking exists.
        loaded = await SnapshotLoader(self._r, self._ctx.tenant_id).shipment(
            shipment, ComposeDocType.PL, ()
        )
        packing = loaded.master.packing
        return loaded.master, packing.shipping_marks if packing else None

    async def _read(
        self,
        shipment: Shipment,
        draft: ShippingInstructionDraft,
        *,
        master: tuple[MasterSnapshot, str | None] | None = None,
    ) -> ShippingInstructionsRead:
        snapshot, marks = master or await self._master(shipment)
        base = master_values(snapshot, marks)
        edits = dict(draft.edits)
        merged = {**base, **edits}
        booking = snapshot.booking
        lines = await self._r.shipments.lines.for_shipment(shipment.id)
        containers = await self._r.shipments.containers.for_shipment(shipment.id)
        return ShippingInstructionsRead.model_validate(
            {
                "shipment_id": shipment.id,
                "version": draft.version,
                "status": status_of(draft).value,
                **merged,
                "booking_number": booking.booking_number if booking else None,
                "vessel_name": booking.vessel_name if booking else None,
                "voyage_no": booking.voyage_no if booking else None,
                "port_of_loading": snapshot.pol_name or snapshot.pol,
                "port_of_discharge": snapshot.pod_name or snapshot.pod,
                "cargo": [
                    SiCargoRow(
                        line_id=row.id,
                        line_no=line.line_no,
                        description=line.description,
                        hs_code=line.hs_code,
                        marks=line.marks,
                        packages_count=line.packages_count,
                        package_type=line.package_type,
                        net_weight=line.net_weight,
                        gross_weight=line.gross_weight,
                        weight_unit=line.weight_unit,
                        volume=line.volume,
                        volume_unit=line.volume_unit,
                    )
                    for row, line in zip(lines, snapshot.lines, strict=True)
                ],
                "containers": [
                    SiContainerRow(
                        container_id=row.id,
                        container_number=c.number,
                        size_type=c.size_type,
                        seal_numbers=list(c.seals),
                        packages=c.packages_count,
                        # The read model uses a single unit for both cargo and VGM.
                        gross_weight=(
                            convert(c.gross_weight, c.content_weight_unit, c.weight_unit)
                            if c.gross_weight is not None
                            and c.content_weight_unit
                            and c.weight_unit
                            else c.gross_weight
                        ),
                        vgm_weight=c.vgm_weight,
                        weight_unit=c.weight_unit or c.content_weight_unit,
                    )
                    for row, c in zip(containers, snapshot.containers, strict=True)
                ],
                "lc_number": snapshot.lc.lc_number if snapshot.lc else None,
                "edited_fields": [f for f in EDITABLE_FIELDS if f in edits],
                "master_values": {f: base[f] for f in EDITABLE_FIELDS if f in edits},
                "document_id": draft.document_id,
                "drafted_version": draft.drafted_version,
                "generated_document_id": draft.generated_document_id,
                "doc_number": draft.doc_number,
                "sent_message_id": draft.sent_message_id,
                "sent_at": draft.sent_at,
                "updated_at": draft.updated_at,
            }
        )


_MISSING: Final = object()
