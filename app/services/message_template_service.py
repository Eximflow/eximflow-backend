"""Message templates (MSG-02; ADR 0097): CRUD, and rendering a template for a record.

A template is saved only if it parses in the sandbox and reads known merge fields; rendering fills
them from the record's master data and reports the ones that have no value (never invented).
Writes need `settings:manage` (the endpoint) and an `If-Match`; archived templates are read-only.
"""

from __future__ import annotations

import builtins
import uuid
from typing import Any

from app.core import channel_hold, clock, copy
from app.core.constants import AuditAction
from app.core.exceptions import ConflictError, NotFoundError, ValidationFailedError
from app.core.http import ensure_version
from app.core.message_constants import MessageChannel, MessagePurpose
from app.core.subjects import SubjectType
from app.core.tenancy import TenantContext
from app.models.messaging import MessageTemplate
from app.models.party import Contact, Party
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.identity import TenantRepository
from app.repositories.messaging import MergeRepository, MessageTemplateRepository
from app.repositories.records import MemberDirectory
from app.schemas.messaging import (
    MergeFieldGroup,
    MessageTemplateCreate,
    MessageTemplatePage,
    MessageTemplateRead,
    MessageTemplateUpdate,
    TemplateRenderRead,
    TemplateRenderRequest,
    WhatsAppTemplateRead,
)
from app.services.compose import formatting as fmt
from app.services.messaging import merge
from app.services.record_support import ensure_can_see_archived, jsonable
from app.services.subject_access import SubjectAccess, ensure_not_archived

SUBJECT = "message_template"
_FIELDS = (
    "name",
    "locale",
    "subject_type",
    "description",
    "subject_template",
    "body_template",
    "whatsapp_template_name",
    "whatsapp_language",
    "whatsapp_parameters",
)

type MergeValues = dict[str, Any]


def template_read(t: MessageTemplate) -> MessageTemplateRead:
    read = MessageTemplateRead.model_validate(t)
    return read.model_copy(update={"purpose_label": copy.MESSAGE_PURPOSE_LABELS[t.purpose]})


def _party_name(p: Party | None) -> str | None:
    return (p.display_name or p.legal_name) if p is not None else None


def _money(amount: Any, currency: str | None) -> str | None:
    return fmt.money(amount, currency) if amount is not None and currency else None


class MessageTemplateService:
    def __init__(
        self,
        ctx: TenantContext,
        access: SubjectAccess,
        templates: MessageTemplateRepository,
        merge_data: MergeRepository,
        tenants: TenantRepository,
        members: MemberDirectory,
        audit: AuditRepository,
        events: EventRepository,
    ) -> None:
        self._ctx = ctx
        self._access = access
        self._templates = templates
        self._m = merge_data
        self._tenants = tenants
        self._members = members
        self._audit = audit
        self._events = events

    # ---------------------------------------------------------------- reads

    @staticmethod
    def catalogue() -> builtins.list[MergeFieldGroup]:
        return [MergeFieldGroup(group=g, fields=list(f)) for g, f in merge.CATALOGUE.items()]

    async def list(
        self,
        *,
        purpose: MessagePurpose | None,
        channel: MessageChannel | None,
        subject_type: SubjectType | None,
        include_archived: bool,
        cursor: str | None,
        limit: int | None,
    ) -> MessageTemplatePage:
        ensure_can_see_archived(self._access.permissions, include_archived)
        rows, next_cursor = await self._templates.search(
            purpose=purpose.value if purpose else None,
            channel=channel.value if channel else None,
            subject_type=subject_type.value if subject_type else None,
            include_archived=include_archived,
            cursor=cursor,
            limit=limit,
        )
        return MessageTemplatePage(items=[template_read(t) for t in rows], next_cursor=next_cursor)

    async def get(self, template_id: uuid.UUID) -> MessageTemplateRead:
        return template_read(await self._require(template_id))

    # ---------------------------------------------------------------- writes

    async def create(self, data: MessageTemplateCreate) -> MessageTemplateRead:
        channel_hold.require_available(data.channel)
        self._check_sources(data.subject_template, data.body_template, data.whatsapp_parameters)
        if await self._templates.name_taken(data.name):
            raise ConflictError(
                copy.MESSAGE_TEMPLATES["name_taken"], details={"code": "name_taken"}
            )
        row = await self._templates.add(
            MessageTemplate(
                tenant_id=self._ctx.tenant_id,
                name=data.name,
                purpose=data.purpose.value,
                channel=data.channel.value,
                locale=data.locale,
                subject_type=data.subject_type.value if data.subject_type else None,
                description=data.description,
                subject_template=data.subject_template,
                body_template=data.body_template,
                whatsapp_template_name=data.whatsapp_template_name,
                whatsapp_language=data.whatsapp_language,
                whatsapp_parameters=list(data.whatsapp_parameters),
                created_by=self._ctx.actor_id,
                updated_by=self._ctx.actor_id,
            )
        )
        await self._templates.refresh(row)
        await self._record(
            row,
            AuditAction.CREATE,
            "message_template.created",
            copy.MESSAGE_TEMPLATES["created"].format(name=row.name),
            {"name": {"from": None, "to": row.name}},
        )
        return template_read(row)

    async def update(
        self, template_id: uuid.UUID, data: MessageTemplateUpdate, *, expected_version: int
    ) -> MessageTemplateRead:
        row = await self._require(template_id, lock=True)
        channel_hold.require_available(row.channel)
        ensure_not_archived(row.archived_at)
        ensure_version(expected_version, row.version)
        sent = data.model_fields_set
        wanted: dict[str, Any] = {}
        for field in _FIELDS:
            if field not in sent:
                continue
            value = getattr(data, field)
            if field == "subject_type" and value is not None:
                value = value.value
            if field == "whatsapp_parameters" and value is None:
                value = []
            if field in ("name", "body_template") and value is None:
                raise ValidationFailedError(
                    copy.MESSAGE_TEMPLATES["invalid"].format(reason=f"{field} can't be empty"),
                    details={"field": field},
                )
            wanted[field] = value
        after = {f: wanted.get(f, getattr(row, f)) for f in _FIELDS}
        if row.channel == MessageChannel.WHATSAPP.value and after["subject_template"]:
            raise ValidationFailedError(
                copy.MESSAGE_TEMPLATES["email_only_subject"], details={"field": "subject_template"}
            )
        if (after["whatsapp_template_name"] is None) != (after["whatsapp_language"] is None):
            raise ValidationFailedError(
                copy.MESSAGE_TEMPLATES["whatsapp_needs_language"],
                details={"field": "whatsapp_language"},
            )
        self._check_sources(
            after["subject_template"], after["body_template"], after["whatsapp_parameters"]
        )
        if "name" in wanted and await self._templates.name_taken(wanted["name"], exclude=row.id):
            raise ConflictError(
                copy.MESSAGE_TEMPLATES["name_taken"], details={"code": "name_taken"}
            )
        changes = {
            f: {"from": jsonable(getattr(row, f)), "to": jsonable(v)}
            for f, v in wanted.items()
            if getattr(row, f) != v
        }
        if not changes:
            return template_read(row)
        for field, value in wanted.items():
            setattr(row, field, value)
        row.version += 1
        row.updated_by = self._ctx.actor_id
        await self._templates.flush()
        await self._templates.refresh(row)
        await self._record(
            row,
            AuditAction.UPDATE,
            "message_template.updated",
            copy.MESSAGE_TEMPLATES["updated"].format(name=row.name),
            changes,
        )
        return template_read(row)

    async def archive(self, template_id: uuid.UUID, *, expected_version: int) -> None:
        row = await self._require(template_id, lock=True)
        ensure_not_archived(row.archived_at)
        ensure_version(expected_version, row.version)
        now = clock.now()
        row.archived_at = now
        row.version += 1
        row.updated_by = self._ctx.actor_id
        await self._templates.flush()
        await self._record(
            row,
            AuditAction.ARCHIVE,
            "message_template.archived",
            copy.MESSAGE_TEMPLATES["archived"].format(name=row.name),
            {"archived_at": {"from": None, "to": now.isoformat()}},
        )

    def _check_sources(
        self, subject: str | None, body: str | None, parameters: builtins.list[str] | None
    ) -> None:
        try:
            merge.check_template(subject, body)
        except merge.MergeTemplateError as exc:
            raise ValidationFailedError(
                exc.message, details={"code": exc.kind, "fields": exc.fields}
            ) from None
        unknown = sorted(
            p
            for p in parameters or []
            if p.split(".")[0] not in merge.CATALOGUE
            or p.split(".")[1] not in merge.CATALOGUE[p.split(".")[0]]
        )
        if unknown:
            raise ValidationFailedError(
                copy.MESSAGE_TEMPLATES["unknown_fields"].format(fields=", ".join(unknown)),
                details={"code": "unknown_fields", "fields": unknown},
            )

    # ---------------------------------------------------------------- render

    async def render(
        self, template_id: uuid.UUID, data: TemplateRenderRequest
    ) -> TemplateRenderRead:
        row = await self._require(template_id)
        await self._access.require(data.subject_type, data.subject_id)
        contact = await self._m.contact(data.contact_id) if data.contact_id else None
        if data.contact_id is not None and contact is None:
            raise ValidationFailedError(
                copy.MESSAGES["contact_missing"].format(party="the party"),
                details={"field": "contact_id"},
            )
        return await self.render_row(row, data.subject_type, data.subject_id, contact)

    async def render_row(
        self,
        row: MessageTemplate,
        subject_type: SubjectType,
        subject_id: uuid.UUID,
        contact: Contact | None,
    ) -> TemplateRenderRead:
        if row.subject_type is not None and row.subject_type != subject_type.value:
            raise ValidationFailedError(
                copy.MESSAGE_TEMPLATES["wrong_subject"].format(
                    kinds=copy.SUBJECT_LABELS.get(row.subject_type, row.subject_type).lower()
                ),
                details={"code": "wrong_subject", "field": "subject_type"},
            )
        values = await self.merge_values(subject_type, subject_id, contact)
        try:
            body = merge.render(row.body_template, values)
            subject = merge.render(row.subject_template, values) if row.subject_template else None
        except merge.MergeTemplateError as exc:
            raise ValidationFailedError(exc.message, details={"code": exc.kind}) from None
        missing = sorted({*body.missing, *(subject.missing if subject else [])})
        whatsapp = None
        if row.whatsapp_template_name and row.whatsapp_language:
            parameters: builtins.list[str] = []
            for name in row.whatsapp_parameters:
                group, _, field = name.partition(".")
                group_values = values.get(group)
                value = group_values.get(field) if isinstance(group_values, dict) else None
                if value in (None, ""):
                    missing = sorted({*missing, name})
                    value = copy.MESSAGE_TEMPLATES["missing"].format(field=name)
                parameters.append(str(value))
            whatsapp = WhatsAppTemplateRead(
                name=row.whatsapp_template_name,
                language=row.whatsapp_language,
                parameters=parameters,
            )
        return TemplateRenderRead(
            template_id=row.id,
            channel=MessageChannel(row.channel),
            subject=subject.text if subject else None,
            body=body.text,
            missing=missing,
            whatsapp_template=whatsapp,
        )

    async def merge_values(
        self, subject_type: SubjectType, subject_id: uuid.UUID, contact: Contact | None
    ) -> MergeValues:
        """Master-data values for the record's merge fields (strings; None = no value)."""
        tenant = await self._tenants.get(self._ctx.tenant_id)
        members = await self._members.by_ids([self._ctx.actor_id]) if self._ctx.actor_id else {}
        sender = members.get(self._ctx.actor_id) if self._ctx.actor_id else None
        values: MergeValues = {
            "company": {
                "name": (tenant.legal_name or tenant.name) if tenant else None,
                "country": fmt.country_name(tenant.country) if tenant else None,
            },
            "sender": {
                "name": sender.full_name if sender else None,
                "email": sender.email if sender else None,
            },
            "contact": {"name": contact.name if contact else None},
            "today": clock.now().date().isoformat(),
        }
        party_id: uuid.UUID | None = None
        shipment_id: uuid.UUID | None = None
        order_id: uuid.UUID | None = None
        lc_id: uuid.UUID | None = None
        if subject_type is SubjectType.DOCUMENT:
            doc = await self._m.document(subject_id)
            if doc is not None:
                values["document"] = {
                    "name": copy.DOCUMENT_TYPES.get(doc.document_type_code, doc.document_type_code),
                    "number": doc.doc_number,
                    "date": doc.issued_on.isoformat()
                    if doc.issued_on
                    else await self._m.generated_date(doc.id),
                }
                shipment_id = doc.shipment_id
        elif subject_type is SubjectType.MESSAGE_THREAD:
            thread = await self._m.thread(subject_id)
            if thread is not None:
                party_id, shipment_id = thread.party_id, thread.shipment_id
        elif subject_type is SubjectType.SHIPMENT:
            shipment_id = subject_id
        elif subject_type is SubjectType.SALES_ORDER:
            order_id = subject_id
        elif subject_type is SubjectType.QUOTATION:
            q = await self._m.quotation(subject_id)
            if q is not None:
                party_id = q.customer_id
                values["quotation"] = {
                    "ref": q.ref,
                    "currency": q.currency,
                    "total": _money(q.total_amount, q.currency),
                    "valid_until": q.valid_until.isoformat() if q.valid_until else None,
                }
        elif subject_type is SubjectType.INVOICE:
            inv = await self._m.invoice(subject_id)
            if inv is not None:
                party_id = inv.customer_id
                values["invoice"] = {
                    "ref": inv.ref,
                    "currency": inv.currency,
                    "total": _money(inv.total_amount, inv.currency),
                    "outstanding": _money(inv.outstanding_amount, inv.currency),
                    "due_date": inv.due_date.isoformat(),
                }
        elif subject_type is SubjectType.PARTY:
            party_id = subject_id
        elif subject_type is SubjectType.LETTER_OF_CREDIT:
            lc_id = subject_id
        if shipment_id is not None:
            s = await self._m.shipment(shipment_id)
            if s is not None:
                booking = await self._m.current_booking(s.id)
                customer = await self._m.party(s.customer_id)
                party_id = party_id or s.customer_id
                order_id = order_id or s.sales_order_id
                lc_id = lc_id or s.lc_id
                values["shipment"] = {
                    "ref": s.ref,
                    "customer": _party_name(customer),
                    "incoterm": s.incoterm,
                    "incoterm_place": s.incoterm_place,
                    "pol": s.pol,
                    "pod": s.pod,
                    "booking_number": booking.booking_number if booking else None,
                    "vessel": booking.vessel_name if booking else None,
                    "voyage": booking.voyage_no if booking else None,
                    "etd": booking.etd.date().isoformat() if booking and booking.etd else None,
                    "eta": booking.eta.date().isoformat() if booking and booking.eta else None,
                    "containers": ", ".join(await self._m.container_numbers(s.id)) or None,
                    "bl_number": await self._m.bl_number(s.id),
                }
        if order_id is not None:
            so = await self._m.sales_order(order_id)
            if so is not None:
                party_id = party_id or so.customer_id
                values["sales_order"] = {
                    "ref": so.ref,
                    "pi_number": so.pi_number,
                    "customer_po": so.customer_po_number,
                    "currency": so.currency,
                    "total": _money(so.total_amount, so.currency),
                }
        if lc_id is not None:
            lc = await self._m.letter_of_credit(lc_id)
            if lc is not None:
                values["letter_of_credit"] = {
                    "number": lc.lc_number,
                    "currency": lc.currency,
                    "amount": _money(lc.amount, lc.currency),
                    "expiry_date": lc.expiry_date.isoformat(),
                    "latest_shipment_date": lc.latest_shipment_date.isoformat()
                    if lc.latest_shipment_date
                    else None,
                }
        if party_id is not None:
            party = await self._m.party(party_id)
            if party is not None:
                values["party"] = {
                    "name": _party_name(party),
                    "country": fmt.country_name(party.country),
                }
        return values

    # ---------------------------------------------------------------- helpers

    async def get_for_send(self, template_id: uuid.UUID) -> MessageTemplate:
        row = await self._require(template_id)
        ensure_not_archived(row.archived_at)
        return row

    async def _require(self, template_id: uuid.UUID, *, lock: bool = False) -> MessageTemplate:
        row = await self._templates.get_live(template_id, lock=lock)
        if row is None:
            raise NotFoundError(
                copy.MESSAGE_TEMPLATES["not_found"], context={"template_id": str(template_id)}
            )
        return row

    async def _record(
        self,
        row: MessageTemplate,
        action: AuditAction,
        event: str,
        line: str,
        changes: dict[str, Any],
    ) -> None:
        await self._audit.record(
            self._ctx,
            action=action,
            subject_type=SUBJECT,
            subject_id=row.id,
            summary=line[:500],
            changes=changes,
        )
        await self._events.append(
            self._ctx,
            type=event,
            subject_type=SUBJECT,
            subject_id=row.id,
            payload={
                "name": row.name,
                "purpose": row.purpose,
                "channel": row.channel,
                "line": line,
            },
        )
