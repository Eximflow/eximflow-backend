"""Approvals: proposals from automations, the queue, decisions, and the outbox undo."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    model_validator,
)

from app.core.approval_constants import (
    ActionType,
    ApprovalRoute,
    ApprovalStatus,
    AutomationKey,
    RecipientClass,
    RejectReasonCode,
    RouteReason,
    action_spec,
    may_propose,
)
from app.core.constants import Channel, OutboxStatus
from app.core.provenance import ContentProvenance, Provenance
from app.schemas.common import CurrencyCode, Decimal4, PositiveMoney, StrictModel
from app.schemas.pagination import Page

Text300 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
Text2000 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
Body = Annotated[str, StringConstraints(min_length=1, max_length=20_000)]
Confidence = Annotated[Decimal, Field(ge=0, le=1, max_digits=5, decimal_places=4)]
RiskFlag = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{1,47}$")]

MESSAGE_CHANNELS = frozenset({Channel.EMAIL, Channel.WHATSAPP})

# Recipients come from master data only (CLAUDE.md rule 3): a payload may never carry an address.
ADDRESS_KEYS = frozenset(
    {
        "to",
        "cc",
        "bcc",
        "email",
        "emails",
        "address",
        "addresses",
        "phone",
        "whatsapp",
        "recipient",
        "recipients",
        "reply_to",
        "from",
        "iban",
        "account_number",
    }
)


def _address_keys(value: object, depth: int = 0) -> set[str]:
    if depth > 6:
        return set()
    found: set[str] = set()
    if isinstance(value, Mapping):
        for key, inner in value.items():
            if str(key).lower() in ADDRESS_KEYS:
                found.add(str(key))
            found |= _address_keys(inner, depth + 1)
    elif isinstance(value, list):
        for inner in value:
            found |= _address_keys(inner, depth + 1)
    return found


class Reasoning(StrictModel):
    """ "Trigger / Reasoning / If approved", as the Approvals screen shows it."""

    trigger: Text2000
    reasoning: Text2000
    if_approved: Text2000


class MessagePayload(StrictModel):
    subject: Annotated[str, StringConstraints(max_length=300)] | None = None
    body: Body
    # Document ids in our storage.
    attachments: Annotated[list[uuid.UUID], Field(max_length=20)] = Field(default_factory=list)
    # --- #681 reissue: attachments that were out of date when the person sent, for the approver.
    out_of_date_document_ids: Annotated[list[uuid.UUID], Field(max_length=80)] = Field(
        default_factory=list
    )
    # --- end #681 reissue


class MoneyIn(StrictModel):
    amount: PositiveMoney
    currency: CurrencyCode


class MoneyRead(BaseModel):
    amount: Decimal4
    currency: str


class ProposalCreate(StrictModel):
    """What an automation proposes. Every automation goes through `ApprovalService.propose`."""

    automation: AutomationKey
    action_type: ActionType
    summary: Text300
    subject_type: Annotated[str, StringConstraints(max_length=64)] | None = None
    subject_id: uuid.UUID | None = None
    channel: Channel | None = None
    recipient_party_id: uuid.UUID | None = None
    recipient_contact_ids: Annotated[list[uuid.UUID], Field(max_length=10)] = Field(
        default_factory=list
    )
    target_system: Annotated[str, StringConstraints(max_length=64)] | None = None
    payload: dict[str, JsonValue]
    reasoning: Reasoning
    confidence: Confidence | None = None
    risk_flags: Annotated[list[RiskFlag], Field(max_length=20)] = Field(default_factory=list)
    money: MoneyIn | None = None
    expires_at: AwareDatetime | None = None
    ai_run_id: uuid.UUID | None = None
    dedupe_key: Annotated[str, StringConstraints(min_length=1, max_length=200)] | None = None
    # Untrusted inbound text the draft answers, for the content scanner (kept truncated).
    inbound_excerpts: Annotated[
        list[Annotated[str, StringConstraints(max_length=4000)]], Field(max_length=5)
    ] = Field(default_factory=list)
    # Proposed by a desk turn (ADR 0211).
    desk_case_id: uuid.UUID | None = None
    desk_turn_id: uuid.UUID | None = None
    # Where it came from (ADR 0213): the least trusted provenance of the facts that triggered it,
    # and who chose the words. Unstated means unknown, and unknown never runs on its own.
    trigger_provenance: Provenance | None = None
    content_provenance: ContentProvenance | None = None
    # The legal entity the approval belongs to (ADR 0130 §3, #631), when the proposer knows it
    # (Purser's drafted quotation); else it is found from the desk case or the subject.
    entity_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _shape(self) -> ProposalCreate:
        spec = action_spec(self.action_type)
        if self.desk_turn_id is not None and self.desk_case_id is None:
            raise ValueError("a desk turn proposes for its case: give desk_case_id")
        if not may_propose(self.automation, self.action_type):
            raise ValueError(f"{self.automation} may not propose {self.action_type}")
        found = _address_keys(self.payload)
        if found:
            raise ValueError(
                "payload must not carry addresses or bank details; recipients come from master "
                f"data (found: {', '.join(sorted(found))})"
            )
        if spec.sends_message:
            if self.channel not in MESSAGE_CHANNELS:
                raise ValueError("a message needs an email or WhatsApp channel")
            if self.recipient_party_id is None or not self.recipient_contact_ids:
                raise ValueError("a message needs a recipient party and at least one contact")
            if len(set(self.recipient_contact_ids)) != len(self.recipient_contact_ids):
                raise ValueError("recipient contacts must be distinct")
            MessagePayload.model_validate(self.payload)
        elif self.recipient_contact_ids:
            raise ValueError("only messages have recipient contacts")
        if spec.affects_money and self.money is None:
            raise ValueError(f"{self.action_type} affects money and needs its value")
        return self


class WhatsAppTemplateRef(StrictModel):
    """A template approved by WhatsApp (Meta) for messages outside the 24-hour window."""

    name: Annotated[str, StringConstraints(pattern=r"^[a-z0-9_]{1,512}$")]
    language: Annotated[str, StringConstraints(pattern=r"^[a-z]{2,3}(_[A-Z]{2})?$")]
    # Body variables in order ({{1}}, {{2}}...), already filled from master data.
    parameters: Annotated[
        list[Annotated[str, StringConstraints(max_length=1024)]], Field(max_length=20)
    ] = Field(default_factory=list)


class ThreadHint(StrictModel):
    """Reply inside the conversation it answers: the connected account it arrived on and the
    provider's thread id (identifiers from the provider, never recipients)."""

    connection_id: uuid.UUID | None = None
    external_thread_id: Annotated[str, StringConstraints(max_length=255)] | None = None


class PersonSendCreate(StrictModel):
    """A message a person wrote and sends themselves (composer, inbox reply; ADR 0096).

    Like a proposal, recipients are a party and its contacts from master data only, and the
    payload may never carry an address."""

    action_type: ActionType
    summary: Text300
    subject_type: Annotated[str, StringConstraints(max_length=64)] | None = None
    subject_id: uuid.UUID | None = None
    channel: Channel
    recipient_party_id: uuid.UUID
    recipient_contact_ids: Annotated[list[uuid.UUID], Field(min_length=1, max_length=10)]
    payload: dict[str, JsonValue]
    reasoning: Reasoning
    # Untrusted inbound text a reply answers, for the content scanner (kept truncated).
    inbound_excerpts: Annotated[
        list[Annotated[str, StringConstraints(max_length=4000)]], Field(max_length=5)
    ] = Field(default_factory=list)
    dedupe_key: Annotated[str, StringConstraints(min_length=1, max_length=200)] | None = None

    @model_validator(mode="after")
    def _shape(self) -> PersonSendCreate:
        if not action_spec(self.action_type).sends_message:
            raise ValueError("only messages can be sent by a person")
        if self.channel not in MESSAGE_CHANNELS:
            raise ValueError("a message needs an email or WhatsApp channel")
        if len(set(self.recipient_contact_ids)) != len(self.recipient_contact_ids):
            raise ValueError("recipient contacts must be distinct")
        found = _address_keys(self.payload)
        if found:
            raise ValueError(
                "payload must not carry addresses or bank details; recipients come from master "
                f"data (found: {', '.join(sorted(found))})"
            )
        extra = {
            k: v for k, v in self.payload.items() if k not in ("whatsapp_template", "in_thread")
        }
        MessagePayload.model_validate(extra)
        if self.payload.get("whatsapp_template") is not None:
            WhatsAppTemplateRef.model_validate(self.payload["whatsapp_template"])
        if self.payload.get("in_thread") is not None:
            ThreadHint.model_validate(self.payload["in_thread"])
        return self


class MessageEdits(StrictModel):
    """What a person may change while approving a message. Recipients are not editable here."""

    subject: Annotated[str, StringConstraints(max_length=300)] | None = None
    body: Body | None = None
    attachments: Annotated[list[uuid.UUID], Field(max_length=20)] | None = None


class ApproveRequest(StrictModel):
    edits: MessageEdits | None = None
    # Create/update an autonomy policy so similar actions run on their own (owner/admin only).
    allow_similar: bool = False


class RejectRequest(StrictModel):
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
    # Why, as a code (ADR 0210 §5.3). Optional for a person; the critical codes (wrong recipient,
    # record, fact or language) count against the automation's autonomy gate.
    reason_code: RejectReasonCode | None = None


class ContactRef(BaseModel):
    id: uuid.UUID
    name: str | None = None


class RecipientRead(BaseModel):
    party_id: uuid.UUID | None
    party_name: str | None = None
    contacts: list[ContactRef]
    recipient_class: RecipientClass | None
    # `new_recipient` when this is the first message to them.
    effective_class: RecipientClass | None
    class_label: str | None
    first_contact: bool


class FindingRead(BaseModel):
    code: str
    label: str
    excerpt: str


class ApprovalRead(BaseModel):
    within_reviewer_limit: bool | None = None
    id: uuid.UUID
    # None for a message a person sent themselves (`sent_by_person`, ADR 0096).
    automation: AutomationKey | None
    automation_name: str
    sent_by_person: bool = False
    action_type: ActionType
    action_label: str
    summary: str
    subject_type: str | None
    subject_id: uuid.UUID | None
    channel: Channel | None
    recipient: RecipientRead
    target_system: str | None
    payload: dict[str, Any]
    reasoning: dict[str, Any]
    confidence: Decimal4 | None
    risk_flags: list[str]
    risk_labels: list[str]
    scan_findings: list[FindingRead]
    money: MoneyRead | None
    expires_at: datetime | None
    route: ApprovalRoute
    route_reason: RouteReason
    route_reason_label: str
    status: ApprovalStatus
    status_label: str
    decided_by: uuid.UUID | None
    decided_at: datetime | None
    decided_by_policy: bool
    final_payload: dict[str, Any] | None
    edit_diff: dict[str, Any] | None
    reject_reason: str | None
    ai_run_id: uuid.UUID | None
    outbox_item_id: uuid.UUID | None
    outbox_not_before: datetime | None = None
    outbox_status: str | None = None
    never_automatic: bool
    # Proposed by a desk (ADR 0211): open the case to see the turn and why.
    desk_case_id: uuid.UUID | None = None
    desk_turn_id: uuid.UUID | None = None
    # Earned autonomy v2 (ADR 0213). None on older approvals.
    trigger_provenance: Provenance | None = None
    content_provenance: ContentProvenance | None = None
    reject_reason_code: RejectReasonCode | None = None
    decided_via: str | None = None
    created_at: datetime
    version: int


class TabCounts(BaseModel):
    all: int
    deadline_risk: int
    money: int
    decisions: int


class ApprovalPage(Page[ApprovalRead]):
    counts: TabCounts


class ProposalOutcome(BaseModel):
    route: ApprovalRoute
    route_reason: RouteReason
    approval: ApprovalRead
    outbox_item_id: uuid.UUID | None = None
    # For automatic actions: until when the undo button works.
    undo_until: datetime | None = None
    # Shadow mode (ADR 0212): the proposal was recorded as this shadow run, not as an approval.
    shadow_run_id: uuid.UUID | None = None


class PersonSendOutcome(BaseModel):
    """The approval recorded for a person's own send and the outbox item that delivers it."""

    approval: ApprovalRead
    outbox_item_id: uuid.UUID
    # Until when `POST /outbox/{id}/undo` cancels it (the undo window, or the scheduled time).
    undo_until: datetime


class OutboxItemRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    kind: str
    status: OutboxStatus
    attempts: int
    not_before: datetime | None
    next_attempt_at: datetime
    sent_at: datetime | None
    provider_message_id: str | None
    approval_id: uuid.UUID | None
    last_error: str | None


class UndoResult(BaseModel):
    outbox_item: OutboxItemRead
    approval_id: uuid.UUID | None
    approval_status: ApprovalStatus | None
