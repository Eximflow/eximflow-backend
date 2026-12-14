"""Send the shipping instructions to the forwarder (SHP-13). The SI document is drafted through
compose like every document (`POST /documents/generate {type: SI}`); sending it is a message from
the shipment through `MessageService` (ADR 0096): recipients from master data only (the
shipment's forwarder, else the booking's, and their contacts, hard rule 3), the outbox with its
undo window, and the person's send is the approval (hard rule 2)."""

from __future__ import annotations

import uuid

from app.core import copy
from app.core.exceptions import ConflictError, NotFoundError, UnprocessableError
from app.core.message_constants import MessageChannel
from app.core.subjects import SubjectType
from app.models.document import Document
from app.models.party import Contact
from app.repositories.compose import GeneratedDocumentRepository
from app.repositories.document import DocumentRepository
from app.repositories.party import ContactRepository
from app.repositories.shipment import ShipmentRepositories
from app.schemas.messaging import MessageCreate, OutboundMessageRead
from app.schemas.shipment_execution import ShippingInstructionsSend
from app.services.message_service import MessageService

SI = "SI"
T = copy.SHIPPING_INSTRUCTIONS


class ShippingInstructionsService:
    def __init__(
        self,
        repos: ShipmentRepositories,
        documents: DocumentRepository,
        contacts: ContactRepository,
        messages: MessageService,
    ) -> None:
        self._r = repos
        self._documents = documents
        self._contacts = contacts
        self._messages = messages

    async def send(
        self, shipment_id: uuid.UUID, data: ShippingInstructionsSend
    ) -> OutboundMessageRead:
        s = await self._r.shipments.get_live(shipment_id)
        if s is None:
            raise NotFoundError(copy.SHIPMENT["not_found"])
        booking = await self._r.bookings.current_for(s.id)
        forwarder = s.forwarder_id or (booking.forwarder_id if booking else None)
        if forwarder is None:
            raise ConflictError(T["no_forwarder"], details={"code": "no_forwarder"})
        contact_ids = data.contact_ids or [(await self._default_contact(forwarder, data)).id]
        document = await self._document(s.id, data.document_id)
        # Compare the immutable render context, not the current booking, to the recipient.
        # Manually uploaded SIs have no generated snapshot.
        generated = await GeneratedDocumentRepository(self._documents.db).by_document(document.id)
        if generated is not None:
            master = generated.context.get("master") or {}
            booking_snapshot = master.get("booking") or {}
            addressed = master.get("addressee") or booking_snapshot.get("forwarder") or {}
            if addressed.get("id") != str(forwarder):
                raise ConflictError(
                    T["forwarder_changed"], details={"code": "si_forwarder_changed"}
                )
        booked = (
            f" / booking {booking.booking_number}" if booking and booking.booking_number else ""
        )
        subject = data.subject
        body = data.body
        if data.template_id is None:
            party = await self._r.parties.get_live(forwarder)
            name = (party.display_name or party.legal_name) if party else ""
            if subject is None and data.channel is MessageChannel.EMAIL:
                subject = T["subject"].format(ref=s.ref, booking=booked)
            if body is None:
                body = T["body"].format(name=name, ref=s.ref, booking=booked)
        sent = await self._messages.send(
            MessageCreate(
                subject_type=SubjectType.SHIPMENT,
                subject_id=s.id,
                channel=data.channel,
                party_id=forwarder,
                contact_ids=contact_ids,
                template_id=data.template_id,
                subject=subject,
                body=body,
                document_ids=[document.id],
                send_at=data.send_at,
                confirm_first_contact=data.confirm_first_contact,
            )
        )
        await self._record_sent(s.id, document.id, sent.id)  # --- #233
        return sent

    # --- #233 si draft (ADR 0353)
    async def _record_sent(
        self, shipment_id: uuid.UUID, document_id: uuid.UUID, message_id: uuid.UUID
    ) -> None:
        from app.repositories.si_draft import SiDraftRepository
        from app.services.si_draft_service import record_sent

        await record_sent(
            SiDraftRepository(self._r.shipments.db),
            shipment_id=shipment_id,
            document_id=document_id,
            message_id=message_id,
        )

    # --- end #233

    async def _default_contact(
        self, party_id: uuid.UUID, data: ShippingInstructionsSend
    ) -> Contact:
        """The forwarder's primary contact first, with an address on the channel."""
        for contact in await self._contacts.for_party(party_id):
            address = contact.email if data.channel is MessageChannel.EMAIL else contact.whatsapp
            if address:
                return contact
        channel = "an email address" if data.channel is MessageChannel.EMAIL else "WhatsApp"
        raise ConflictError(
            T["no_contact"].format(channel=channel), details={"code": "no_forwarder_contact"}
        )

    async def _document(self, shipment_id: uuid.UUID, document_id: uuid.UUID | None) -> Document:
        if document_id is None:
            current = await self._documents.current_for_subject(
                subject="shipment", subject_id=shipment_id, type_code=SI
            )
            if current is None:
                raise ConflictError(T["not_drafted"], details={"code": "si_not_drafted"})
            return current
        doc = await self._documents.get_doc(document_id)
        if (
            doc is None
            or doc.shipment_id != shipment_id
            or doc.document_type_code != SI
            or not doc.is_current
        ):
            raise UnprocessableError(T["wrong_document"], details={"code": "si_document_wrong"})
        return doc
